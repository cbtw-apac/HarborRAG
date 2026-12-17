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

        A document of another tenant is absent from the result, never returned.
        ``source_item_to_document`` of each identity maps the requested parent keys that
        exist under the same connection to their document ids. A retired parent, one
        without an active version, is still mapped: its attachments can outlive it.
        """
        ...
