"""The caller's access scope as a Qdrant filter.

The only place that turns an ``AccessScope`` into Qdrant conditions. Dense, sparse and fused
searches and facets all build their filter here, and a missing scope is refused before any
translation.
"""

from __future__ import annotations

from harborrag_adapters.repositories.vector.qdrant.mapping import (
    QdrantMapper,
    SdkModels,
    SdkValue,
)
from harborrag_core.indexing import (
    SystemIndexRead,
    VectorAccess,
    VectorFilter,
    require_vector_access,
)
from harborrag_core.ingestion.labels import LABEL_PROJECT_KEY, LABEL_SOURCE_KEY, LABEL_TENANT_KEY
from harborrag_core.schemas.ids import TenantId
from harborrag_core.security.context import AccessScope, ScopeCoverage


def access_filter(
    access: VectorAccess,
    user_filter: VectorFilter | None,
    *,
    index_name: str,
    tenant_id: TenantId,
    models: SdkModels,
) -> SdkValue | None:
    """Build the filter that confines a search to the caller's scope.

    The scope sits under ``must``, and the user filter is its own nested filter, so a user
    ``should`` can never join the scope's project and source arms.

    Args:
        access: The caller's scope or a system read of ``index_name``.
        user_filter: The caller's own conditions, if any.
        index_name: Index about to be read.
        tenant_id: Tenant the search runs for.
        models: The Qdrant SDK models module.

    Returns:
        The filter, or ``None`` for a system read with no user filter.

    Raises:
        HarborAccessFilterRequiredError: ``access`` is missing, reaches nothing, names another
            tenant, or is a system read of another index.
    """
    checked = require_vector_access(access, index_name=index_name, tenant_id=tenant_id)
    if isinstance(checked, SystemIndexRead):
        return QdrantMapper.filter(user_filter, models)
    must = [
        models.FieldCondition(
            key=LABEL_TENANT_KEY, match=models.MatchValue(value=str(checked.tenant_id))
        )
    ]
    if checked.coverage is ScopeCoverage.PARTIAL:
        must.append(_scope_arms(checked, models))
    user_conditions = QdrantMapper.filter(user_filter, models)
    if user_conditions is not None:
        must.append(user_conditions)
    return models.Filter(must=must, should=None, must_not=None)


def _scope_arms(scope: AccessScope, models: SdkModels) -> SdkValue:
    """Match a point in any of the scope's projects or sources; empty arms are left out."""
    arms: dict[str, list[str]] = {
        LABEL_PROJECT_KEY: sorted(str(item) for item in scope.project_ids),
        LABEL_SOURCE_KEY: sorted(str(item) for item in scope.source_ids),
    }
    return models.Filter(
        must=None,
        should=[
            models.FieldCondition(key=key, match=models.MatchAny(any=ids))
            for key, ids in arms.items()
            if ids
        ],
        must_not=None,
    )
