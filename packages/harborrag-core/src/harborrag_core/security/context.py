from __future__ import annotations

from typing import Literal

from pydantic import Field

from harborrag_core.base import StrictModel
from harborrag_core.schemas.ids import TenantId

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


class AccessContext(StrictModel):
    """Required principal and tenant boundary for every HarborRAG operation."""

    principal_id: str = Field(min_length=1, max_length=255)
    tenant_id: TenantId
    corpus_mode: CorpusMode = "source_acl"

    @classmethod
    def system(cls, tenant_id: str | TenantId) -> AccessContext:
        """Build the explicit identity used by trusted background execution."""

        return cls(principal_id="harborrag-runtime", tenant_id=TenantId(tenant_id))
