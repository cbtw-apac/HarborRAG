"""Shared constants and row access for the FalkorDB knowledge-graph modules."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from harborrag_adapters.repositories.graph.falkordb.client import FalkorDBClient
from harborrag_adapters.repositories.graph.falkordb.mapping import FalkorDBMapper
from harborrag_core.chunking import RelationType
from harborrag_core.contracts.errors import HarborDeadlineExceeded
from harborrag_core.ingestion import KnowledgeNodeKind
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

    When the readable documents are too many to list, ``$documents_by_source_scope``
    admits every document of the readable source scopes instead. That superset only
    bounds the read: the caller still checks each returned document's permissions.
    """
    return f"""(
        $access_unrestricted
        OR ({variable}.document_id IS NOT NULL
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
            AND {variable}.ownership_scope = 'tenant'
            AND $tenant_visible)
    )"""


def access_parameters(scope: GraphAccessScope | None) -> dict[str, Any]:
    """Encode an absent legacy scope distinctly from an explicit deny-all scope."""
    return {
        "access_unrestricted": scope is None or scope.tenant_shared,
        "authorized_document_ids": list(scope.document_ids) if scope is not None else [],
        "documents_by_source_scope": (
            scope is not None and scope.document_access == GraphDocumentAccess.BY_SOURCE_SCOPE
        ),
        "authorized_source_scope_ids": (list(scope.source_scope_ids) if scope is not None else []),
        "tenant_visible": scope.tenant_visible if scope is not None else True,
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
