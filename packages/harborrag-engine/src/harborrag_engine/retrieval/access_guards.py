"""Refusals that keep retrieval inside the caller's access scope.

Graph lanes stay closed until graph reads carry the caller's scope, and a vector read never
runs without a scope that reaches something.
"""

from __future__ import annotations

from typing import NoReturn

from harborrag_core.contracts.errors import GraphSearchClosedError, HarborAccessFilterRequiredError
from harborrag_core.schemas.vector import VECTOR_ACCESS_REQUIRED_MESSAGE
from harborrag_core.security import AccessContext, AccessScope, ScopeCoverage
from harborrag_core.storage import StorageOperationContext

GRAPH_SEARCH_CLOSED_MESSAGE = "graph search is closed"


def refuse_graph_search() -> NoReturn:
    """Refuse a request for a graph lane.

    Raises:
        GraphSearchClosedError: Always; graph reads do not carry the caller's scope yet.
    """
    raise GraphSearchClosedError(GRAPH_SEARCH_CLOSED_MESSAGE)


def readable_scope(access: AccessContext) -> AccessScope | None:
    """Return the caller's scope, or ``None`` when it is absent or reaches nothing.

    A use case returns its empty answer on ``None``, before any embedding or store call.

    Args:
        access: The caller.

    Returns:
        The caller's scope when it reaches part of the tenant, else ``None``.
    """
    scope = access.scope
    if scope is None or scope.coverage is ScopeCoverage.NOTHING:
        return None
    return scope


def caller_scope(context: StorageOperationContext) -> AccessScope:
    """Return the scope of the caller ``context`` runs for.

    Args:
        context: Storage context of the read.

    Returns:
        The caller's scope.

    Raises:
        HarborAccessFilterRequiredError: The caller has no scope, or one that reaches nothing.
    """
    scope = readable_scope(context.access)
    if scope is None:
        raise HarborAccessFilterRequiredError(VECTOR_ACCESS_REQUIRED_MESSAGE)
    return scope
