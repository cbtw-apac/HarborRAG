"""Port for reading what the document table knows about many documents at once."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

from harborrag_core.domain.document_ref import DocumentIdentity


@runtime_checkable
class DocumentIdentityLookup(Protocol):
    """One batched read of the document table, scoped to a tenant."""

    async def document_identities(
        self,
        tenant_id: str,
        document_ids: Sequence[str],
        parent_source_keys: Sequence[str] = (),
    ) -> Mapping[str, DocumentIdentity]:
        """Return the identity of each requested document of ``tenant_id``.

        This read is idempotent. Omit missing and foreign documents. Map requested
        parent source keys only within the child's tenant, connector and connection.
        Include retired parents because their attachments may remain active.
        Authorization to show a parent ID is a separate check. Propagate lookup
        errors and cancellation so callers can distinguish them from missing rows.
        """
        ...
