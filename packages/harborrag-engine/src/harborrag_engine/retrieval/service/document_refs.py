"""Complete the document references of one call with a single batched lookup.

Payloads indexed before the document keys existed lack some of them. The resolver reads the
document table once for every document of the call that needs it, never once per chunk, and
never adds an LLM call: the same input always gives the same references.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from harborrag_core.domain.document_ref import (
    DocumentRef,
    DocumentRefDraft,
    complete_ref,
)
from harborrag_core.ports.document_identity import DocumentIdentityLookup

logger = logging.getLogger("harborrag.engine.retrieval.service.document_refs")


class DocumentRefResolver:
    """Turn drafts into complete references, filling gaps from the document table.

    Args:
        lookup: The document table reader; ``None`` leaves gaps as ``None``.
    """

    def __init__(self, lookup: DocumentIdentityLookup | None) -> None:
        self._lookup = lookup

    async def resolve(
        self, tenant_id: str, drafts: Sequence[DocumentRefDraft]
    ) -> list[DocumentRef]:
        """Return one reference per draft, in order, using at most one lookup.

        The lookup is scoped to ``tenant_id``; a document it does not return keeps its
        payload values. A failed lookup is logged and leaves the gaps ``None`` rather
        than failing the tool, since the chunk itself was already authorized.
        """
        needing = [draft for draft in drafts if draft.needs_lookup]
        identities: dict[str, object] = {}
        if needing and self._lookup is not None:
            try:
                found = await self._lookup.document_identities(
                    tenant_id,
                    tuple(dict.fromkeys(draft.ref.document_id for draft in needing)),
                    tuple(
                        dict.fromkeys(
                            draft.parent_source_key
                            for draft in needing
                            if draft.parent_source_key is not None
                        )
                    ),
                )
                identities = dict(found)
            except Exception:  # noqa: BLE001 - the references degrade; the chunk is still valid
                logger.warning("Document reference lookup failed", exc_info=True)
        return [
            complete_ref(draft, identities.get(draft.ref.document_id))  # type: ignore[arg-type]
            if draft.needs_lookup
            else draft.ref
            for draft in drafts
        ]
