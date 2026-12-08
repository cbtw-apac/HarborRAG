"""The principal, tenant and access scope that bound every HarborRAG operation."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from harborrag_core.base import StrictModel
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId

CorpusMode = Literal["source_acl", "tenant_shared"]

ALL_TENANTS = "*"
"""A shared tenant ID that shares the corpus of every tenant a caller names.

No tenant can hold data under this name: every store requires a tenant ID that
begins with a letter or digit.
"""


def corpus_mode_for_tenant(
    mode: CorpusMode,
    shared_tenant_id: str | None,
    tenant_id: str | None,
) -> CorpusMode:
    """Return the corpus mode a request for ``tenant_id`` reads on.

    Args:
        mode: The configured corpus access mode.
        shared_tenant_id: The tenant whose corpus is shared, or ``ALL_TENANTS``
            to share the corpus of every tenant.
        tenant_id: The tenant the request is scoped to.

    Returns:
        ``mode`` when ``tenant_id`` is the shared tenant, or any tenant under
        ``ALL_TENANTS``; ``source_acl`` otherwise, and always when no tenant is named.
    """
    if not tenant_id or not shared_tenant_id:
        return "source_acl"
    if shared_tenant_id in {ALL_TENANTS, tenant_id}:
        return mode
    return "source_acl"


class ScopeCoverage(StrEnum):
    """How much of its tenant a scope reaches."""

    NOTHING = "nothing"
    TENANT = "tenant"
    PARTIAL = "partial"


class AccessScope(StrictModel):
    """The part of one tenant a caller may read.

    ``PARTIAL`` needs at least one project or source ID; the other coverages take none.
    """

    tenant_id: TenantId
    coverage: ScopeCoverage
    project_ids: frozenset[ProjectId] = frozenset()
    source_ids: frozenset[SourceId] = frozenset()

    @model_validator(mode="after")
    def _ids_match_coverage(self) -> Self:
        has_ids = bool(self.project_ids or self.source_ids)
        if (self.coverage is ScopeCoverage.PARTIAL) != has_ids:
            raise ValueError("a partial scope needs project or source IDs; other scopes take none")
        return self

    @classmethod
    def nothing(cls, tenant_id: TenantId) -> AccessScope:
        """Build a scope that reaches nothing in the tenant."""
        return cls(tenant_id=tenant_id, coverage=ScopeCoverage.NOTHING)

    @classmethod
    def whole_tenant(cls, tenant_id: TenantId) -> AccessScope:
        """Build a scope that reaches the whole tenant."""
        return cls(tenant_id=tenant_id, coverage=ScopeCoverage.TENANT)

    def fingerprint(self) -> str:
        """Return a SHA-256 hex digest that is the same for equal scopes in any process."""
        canonical = json.dumps(
            [
                str(self.tenant_id),
                self.coverage.value,
                sorted(self.project_ids),
                sorted(self.source_ids),
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


class AccessContext(StrictModel):
    """Required principal and tenant boundary for every HarborRAG operation.

    ``scope`` is the part of the tenant the principal may read; ``None`` means nothing.
    """

    principal_id: str = Field(min_length=1, max_length=255)
    tenant_id: TenantId
    corpus_mode: CorpusMode = "source_acl"
    scope: AccessScope | None = None

    @classmethod
    def system(cls, tenant_id: str | TenantId) -> AccessContext:
        """Build the explicit identity used by trusted background execution.

        Args:
            tenant_id: Tenant the background work runs for.

        Returns:
            A context whose scope is the whole tenant.
        """
        tenant = TenantId(tenant_id)
        return cls(
            principal_id="harborrag-runtime",
            tenant_id=tenant,
            scope=AccessScope.whole_tenant(tenant),
        )
