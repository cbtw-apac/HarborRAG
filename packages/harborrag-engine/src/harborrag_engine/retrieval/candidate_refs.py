"""What the access final check reads from a search hit, and the drop counts callers see.

An out-of-scope drop means the vector labels and the permission store disagree. Its count
goes to telemetry only, never into a caller's diagnostics, so a caller cannot learn that a
document it may not read matched.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeGuard

from harborrag_core.indexing import VectorSearchResult
from harborrag_core.schemas.ids import DocumentId, DocumentVersionId
from harborrag_core.security.access_rules import CandidateRef
from harborrag_engine.security import DropReason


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
