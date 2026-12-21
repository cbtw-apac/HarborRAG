"""The principal, tenant and access scope that bound every HarborRAG operation."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, model_validator

from harborrag_core.base import StrictModel
from harborrag_core.domain import validation
from harborrag_core.schemas.ids import ProjectId, SourceId, TenantId


def _named_tenant(value: object) -> object:
    """Return ``value`` when it names one tenant that a tenant record accepts.

    It runs before the field's own validation, which strips a string, so a padded tenant ID
    is refused, not trimmed. The rule is ``require_tenant_id``, looked up when called: the
    validation module imports this package, so it may still be loading when this module is.

    Args:
        value: The tenant ID as given.

    Returns:
        ``value``, unchanged. One that is no string is left to the field's own validation.

    Raises:
        ValueError: ``value`` is not a tenant ID that ``require_tenant_id`` accepts.
    """
    if isinstance(value, str):
        validation.require_tenant_id(value)
    return value


_NamedTenantId = Annotated[TenantId, BeforeValidator(_named_tenant)]
"""A tenant ID that ``require_tenant_id`` accepts as given, so never ``*`` or a padded one."""


class ScopeCoverage(StrEnum):
    """How much of its tenant a scope reaches."""

    NOTHING = "nothing"
    TENANT = "tenant"
    PARTIAL = "partial"


class AccessScope(StrictModel):
    """The part of one tenant a caller may read.

    ``PARTIAL`` needs at least one project or source ID; the other coverages take none.

    Attributes:
        tenant_id: The tenant the scope lies in; ``*`` and IDs no tenant record accepts are
            refused.
        coverage: How much of the tenant the scope reaches.
        project_ids: Projects a partial scope reaches.
        source_ids: Sources a partial scope reaches.
    """

    tenant_id: _NamedTenantId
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

    Only the scope decides what the principal may read. No other field widens it.

    Attributes:
        principal_id: Who acts, 1 to 255 characters.
        tenant_id: The one tenant the operation runs in; ``*`` and IDs no tenant record
            accepts are refused, so an SDK read fails before any store call.
        scope: The part of the tenant the principal may read; ``None`` means nothing.
    """

    principal_id: str = Field(min_length=1, max_length=255)
    tenant_id: _NamedTenantId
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
