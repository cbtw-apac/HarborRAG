"""What the access final check reads from a search hit or a document snapshot.

The first check of a read by ID makes exactly one permission-store lookup whether or not
the ID resolves, so an item outside the caller's grants costs and fails like a missing one.
Also the drop counts callers see. An out-of-scope drop means the vector labels and the
permission store disagree. Its count goes to telemetry only, never into a caller's
diagnostics, so a caller cannot learn that a document it may not read matched.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TypeGuard

from harborrag_core.indexing import VectorSearchResult
from harborrag_core.ingestion import DocumentVersionSnapshot
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_core.security import AccessScope
from harborrag_core.security.access_rules import ABSENT_DOCUMENT_ID, CandidateRef
from harborrag_engine.security import AccessService, DropReason

_ABSENT_DOCUMENT = CandidateRef(ABSENT_DOCUMENT_ID, DocumentVersionId(ABSENT_DOCUMENT_ID))
"""The reference a read by ID checks when it found nothing.

Its version is never compared, because the store never knows its document.
"""


def candidate_ref(candidate: VectorSearchResult) -> CandidateRef | None:
    """Return the document and version a hit came from, or ``None`` when either is missing.

    Args:
        candidate: A vector hit whose payload names its ``document_id`` and
            ``document_version_id``.

    Returns:
        The reference, or ``None`` when either ID is absent, not text or blank, so the
        final check drops the hit as malformed.
    """
    document_id = candidate.payload.get("document_id")
    document_version_id = candidate.payload.get("document_version_id")
    if _is_text(document_id) and _is_text(document_version_id):
        return CandidateRef(DocumentId(document_id), DocumentVersionId(document_version_id))
    return None


async def kept_by_id[T](
    access: AccessService,
    scope: AccessScope,
    candidates: Sequence[T],
    *,
    ref: Callable[[T], CandidateRef | None],
) -> tuple[T, ...]:
    """Return the candidates of a read by ID that the final check keeps, after one store lookup.

    The final check makes no lookup when no candidate names a document. A read by ID
    whose ID resolved to nothing then checks ``ABSENT_DOCUMENT_ID`` instead and keeps
    nothing. So a missing item costs the same one lookup as one outside ``scope``, and
    fails the same way when the permission store is down.

    Args:
        access: Access service whose final check decides.
        scope: The caller's scope.
        candidates: What the read found for the requested IDs; may be empty.
        ref: Gives the document and version a candidate came from, or ``None``.

    Returns:
        The kept candidates, in input order.

    Raises:
        HarborAuthorizationUnavailableError: The permission store could not be read.
    """
    if any(ref(candidate) is not None for candidate in candidates):
        return (await access.final_check(scope, candidates, ref=ref)).kept
    await access.final_check(scope, (_ABSENT_DOCUMENT,), ref=lambda probe: probe)
    return ()


async def readable_snapshot(
    access: AccessService,
    scope: AccessScope,
    document_id: str,
    snapshot: DocumentVersionSnapshot | None,
) -> DocumentVersionSnapshot | None:
    """Return the snapshot when the final check keeps the document at its version.

    The check reads the document's labels and ACTIVE version fresh from the permission
    store, so a document outside ``scope``, unknown to the store, or no longer ACTIVE at
    the snapshot's version is not kept. Without a snapshot it makes the same one lookup
    and keeps nothing.

    Args:
        access: Access service whose final check decides.
        scope: The caller's scope.
        document_id: The document the caller asked for.
        snapshot: The document's active version as the snapshot reader found it, if any.

    Returns:
        ``snapshot`` when the caller may read ``document_id`` at its version, else ``None``.

    Raises:
        HarborAuthorizationUnavailableError: The permission store could not be read.
    """
    kept = await kept_by_id(
        access,
        scope,
        () if snapshot is None else (snapshot,),
        ref=lambda read: CandidateRef(DocumentId(document_id), read.document_version_id),
    )
    return kept[0] if kept else None


def public_drop_counts(dropped: Mapping[DropReason, int]) -> tuple[int, int, int]:
    """Return the drop counts a caller may see: stale, unpublished and malformed.

    Args:
        dropped: Drops per reason of one retrieval; reasons that did not occur may be absent.

    Returns:
        The ``NOT_ACTIVE``, ``UNKNOWN_DOCUMENT`` and ``MALFORMED`` counts, in that order.
        ``OUT_OF_SCOPE`` drops are never part of them.
    """
    return (
        dropped.get(DropReason.NOT_ACTIVE, 0),
        dropped.get(DropReason.UNKNOWN_DOCUMENT, 0),
        dropped.get(DropReason.MALFORMED, 0),
    )


def _is_text(value: object) -> TypeGuard[str]:
    """Tell whether ``value`` is a string with something besides whitespace."""
    return isinstance(value, str) and bool(value.strip())
