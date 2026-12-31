"""The caller's access scope as a Cypher predicate and its parameters.

The only place that turns a ``GraphAccessScope`` into Cypher. Every graph read builds the
parameters here before its first statement, so a missing scope never reaches FalkorDB.
"""

from __future__ import annotations

from typing import Any

from harborrag_adapters.repositories.graph.falkordb.knowledge_support import TENANT_OWNED
from harborrag_core.ports.indexing import require_graph_access
from harborrag_core.retrieval import GraphAccessScope
from harborrag_core.retrieval.graph import GraphDocumentAccess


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
        HarborAccessFilterRequiredError: ``scope`` is missing.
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
