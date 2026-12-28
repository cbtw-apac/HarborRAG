"""Resolve missing source identities in one batch and authorize parent IDs separately."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace

from harborrag_core.contracts.errors import HarborAuthorizationUnavailableError
from harborrag_core.domain.document_ref import (
    DocumentIdentity,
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
        """Bind the optional identity reader and parent permission authority."""
        self._lookup = lookup
        self._permissions = permissions

    async def resolve(
        self, context: StorageOperationContext, drafts: Sequence[DocumentRefDraft]
    ) -> list[DocumentRef]:
        """Return one reference per draft, in order, using at most one lookup.

        Look up identities only in the tenant of ``context``. Missing rows and lookup
        failures leave the draft values intact. A parent can belong to another
        source scope, so withhold its ID unless the caller can read it. Callers
        check publication and access to the chunks after resolution.
        """
        needing = [draft for draft in drafts if draft.needs_lookup]
        identities: Mapping[str, DocumentIdentity] = {}
        if needing and self._lookup is not None:
            try:
                async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                    identities = await self._lookup.document_identities(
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
            except Exception as error:
                # Provider exceptions can contain source keys or SQL parameters.
                logger.warning(
                    "Document reference lookup failed", extra={"error_code": type(error).__name__}
                )
        refs = [
            complete_ref(draft, identities.get(draft.ref.document_id))
            if draft.needs_lookup
            else draft.ref
            for draft in drafts
        ]
        return await self._without_hidden_parents(context, drafts, refs)

    async def _without_hidden_parents(
        self,
        context: StorageOperationContext,
        drafts: Sequence[DocumentRefDraft],
        refs: list[DocumentRef],
    ) -> list[DocumentRef]:
        """Clear each parent the caller may not read, or that cannot be checked.

        An attachment's link opens its parent page, so the link goes with the
        parent: an attachment keeps its URL only when its parent resolved and is
        readable. This also drops an attachment's own link in that case.
        """
        parents = tuple(
            dict.fromkeys(
                ref.parent_document_id for ref in refs if ref.parent_document_id is not None
            )
        )
        readable: set[str] = set()
        if parents and self._permissions is not None:
            try:
                readable = await self._permissions.readable_document_ids(parents, context)
            except HarborAuthorizationUnavailableError:
                logger.warning("Parent documents withheld: their permissions are unavailable")
        return [
            _with_parent_shown(ref, draft.parent_source_key is not None, readable)
            for draft, ref in zip(drafts, refs, strict=True)
        ]


def _with_parent_shown(ref: DocumentRef, attached: bool, readable: set[str]) -> DocumentRef:
    """Keep a reference whose parent is readable or absent; else clear parent and URL."""
    if ref.parent_document_id in readable:
        return ref
    if ref.parent_document_id is None and not attached:
        return ref
    return replace(ref, parent_document_id=None, url=None)
