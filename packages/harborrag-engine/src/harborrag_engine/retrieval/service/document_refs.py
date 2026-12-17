"""Complete the document references of one call with a single batched lookup.

Payloads indexed before the document keys existed lack some of them. The resolver reads the
document table once for every document of the call that needs it, never once per chunk, and
never adds an LLM call: the same input always gives the same references.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.domain.document_ref import (
    DocumentRef,
    DocumentRefDraft,
    complete_ref,
)
from harborrag_core.ports.document_identity import DocumentIdentityLookup
from harborrag_core.storage import StorageOperationContext

from .permissions import RetrievalPermissions

logger = logging.getLogger("harborrag.engine.retrieval.service.document_refs")

_LOOKUP_TIMEOUT_SECONDS = 2.0
"""Longest wait for the document table, well inside the readers' own deadline."""


class DocumentRefResolver:
    """Turn drafts into complete references, filling gaps from the document table.

    Args:
        lookup: The document table reader; ``None`` leaves gaps as ``None``.
        permissions: Decides which parent documents the caller may be shown; ``None``
            withholds every parent.
    """

    def __init__(
        self,
        lookup: DocumentIdentityLookup | None,
        permissions: RetrievalPermissions | None = None,
    ) -> None:
        self._lookup = lookup
        self._permissions = permissions

    async def resolve(
        self, context: StorageOperationContext, drafts: Sequence[DocumentRefDraft]
    ) -> list[DocumentRef]:
        """Return one reference per draft, in order, using at most one lookup.

        The lookup is scoped to the tenant of ``context``; a document it does not return keeps its
        payload values. A failed or stalled lookup is logged and leaves the gaps ``None`` rather
        than failing the tool, since the chunk itself was already authorized.
        That authorization does not cover an attachment's parent, which can sit in
        another source scope, so each parent is checked on its own and withheld unless
        the caller may read it.
        """
        needing = [draft for draft in drafts if draft.needs_lookup]
        identities: dict[str, object] = {}
        if needing and self._lookup is not None:
            try:
                async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                    found = await self._lookup.document_identities(
                        str(context.tenant_id),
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
        refs = [
            complete_ref(draft, identities.get(draft.ref.document_id))  # type: ignore[arg-type]
            if draft.needs_lookup
            else draft.ref
            for draft in drafts
        ]
        return await self._without_hidden_parents(context, refs)

    async def _without_hidden_parents(
        self, context: StorageOperationContext, refs: list[DocumentRef]
    ) -> list[DocumentRef]:
        """Clear each parent id the caller may not read, or that cannot be checked."""
        parents = tuple(
            dict.fromkeys(
                ref.parent_document_id for ref in refs if ref.parent_document_id is not None
            )
        )
        if not parents:
            return refs
        readable: set[str] = set()
        if self._permissions is not None:
            try:
                readable = await self._permissions.readable_document_ids(parents, context)
            except HarborAuthorizationUnavailableError:
                logger.warning("Parent documents withheld: their permissions are unavailable")
        return [
            ref
            if ref.parent_document_id is None or ref.parent_document_id in readable
            else replace(ref, parent_document_id=None)
            for ref in refs
        ]
