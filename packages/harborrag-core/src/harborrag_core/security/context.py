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


PLATFORM_TENANT_ID = TenantId("__platform__")
"""Reserved tenant of platform contexts.

It names no real tenant, so a repository that enforces ``context.tenant_id`` matches no
rows for it, and ``AccessContext`` refuses it as the tenant of a tenant context.
"""


class AccessContext(StrictModel):
    """Required principal and tenant boundary for every HarborRAG operation.

    ``boundary`` is ``tenant`` for everything bound to one tenant. ``platform`` is the
    explicit administrative boundary for operations that are global by nature, such as
    looking a key up by its ID before its tenant is known, or tenant discovery; it goes
    with ``PLATFORM_TENANT_ID`` and no scope. ``scope`` is the part of the tenant the
    principal may read, always of ``tenant_id``; ``None`` means nothing.
    """

    principal_id: str = Field(min_length=1, max_length=255)
    tenant_id: TenantId
    corpus_mode: CorpusMode = "source_acl"
    boundary: Literal["tenant", "platform"] = "tenant"
    scope: AccessScope | None = None

    @model_validator(mode="after")
    def _boundary_and_scope_match_tenant(self) -> Self:
        is_platform = self.boundary == "platform"
        if is_platform != (self.tenant_id == PLATFORM_TENANT_ID):
            raise ValueError("the platform boundary and the reserved platform tenant go together")
        if is_platform and self.scope is not None:
            raise ValueError("a platform context reads no tenant data and takes no scope")
        if self.scope is not None and self.scope.tenant_id != self.tenant_id:
            raise ValueError("the scope must belong to the context's tenant")
        return self

    @classmethod
    def platform(cls, principal_id: str) -> AccessContext:
        """Build the explicit administrative identity for operations with no tenant.

        Args:
            principal_id: Operator or service performing the operation.

        Returns:
            A platform context on the reserved tenant, with no scope.
        """
        return cls(principal_id=principal_id, tenant_id=PLATFORM_TENANT_ID, boundary="platform")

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
