"""The SQL condition that confines a read of ``documents`` to a caller's access scope.

It selects what ``in_scope`` lets a caller read, as the vector search filter does. A document
without labels never matches, and a missing scope or one that reaches nothing matches no row.
"""

from __future__ import annotations

from typing import assert_never

from sqlalchemy import ColumnElement, Table, and_, false, or_

from harborrag_core.security.context import AccessScope, ScopeCoverage


def scope_condition(scope: AccessScope | None, documents: Table) -> ColumnElement[bool]:
    """Return the condition a ``documents`` row meets when ``scope`` reaches it.

    Args:
        scope: The caller's scope; ``None`` reaches nothing.
        documents: The ``documents`` table.

    Returns:
        ``false()`` for a missing scope or one that reaches nothing. Otherwise the row must
        be the scope's tenant's and carry both labels, and for a partial scope its project or
        its source must be one the scope names.
    """
    if scope is None:
        return false()
    match scope.coverage:
        case ScopeCoverage.NOTHING:
            return false()
        case ScopeCoverage.TENANT:
            return _labelled_in_tenant(scope, documents)
        case ScopeCoverage.PARTIAL:
            return and_(
                _labelled_in_tenant(scope, documents),
                or_(false(), *_named_arms(scope, documents)),
            )
        case _:
            assert_never(scope.coverage)


def _labelled_in_tenant(scope: AccessScope, documents: Table) -> ColumnElement[bool]:
    """Match a row of the scope's tenant that carries a project and a source label."""
    return and_(
        documents.c.tenant_id == scope.tenant_id,
        documents.c.project_id.is_not(None),
        documents.c.source_id.is_not(None),
    )


def _named_arms(scope: AccessScope, documents: Table) -> list[ColumnElement[bool]]:
    """Match a row in a project or a source the scope names; a scope naming none adds no arm."""
    arms: list[ColumnElement[bool]] = []
    if scope.project_ids:
        arms.append(documents.c.project_id.in_(sorted(scope.project_ids)))
    if scope.source_ids:
        arms.append(documents.c.source_id.in_(sorted(scope.source_ids)))
    return arms
