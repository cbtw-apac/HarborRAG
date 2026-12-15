"""The read decision an admin sees for a user or a key, with the document's labels."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from harborrag_core.schemas.ids import DocumentVersionId
from harborrag_core.security.access_admin import AccessExplanation, KeyRecord
from harborrag_core.security.access_rules import DenyReason, DocumentFacts, read_decision
from harborrag_core.security.grants import Grant

_NO_VERSION = DocumentVersionId("")
"""Asked for when a document has no ACTIVE version; no stored version has an empty ID."""


def explanation(grants: Sequence[Grant], facts: DocumentFacts) -> AccessExplanation:
    """Explain the read decision on a document's ACTIVE version.

    A missing grant is the reason before a missing ACTIVE version, as in ``read_decision``:
    publishing the document would not let a subject without a grant read it.

    Args:
        grants: Grants of the user or group to explain.
        facts: The document's labels and ACTIVE version.

    Returns:
        The decision, the deciding grant or refusal reason, and the document's labels.
    """
    decision = read_decision(grants, facts, facts.active_version_id or _NO_VERSION)
    return AccessExplanation(
        allowed=decision.allowed,
        grant_id=decision.grant_id,
        reason=decision.reason,
        labels=facts.labels,
    )


def key_explanation(key: KeyRecord, owner: AccessExplanation, now: datetime) -> AccessExplanation:
    """Explain a key: a revoked or expired one reads nothing, a live one what its owner reads.

    Args:
        key: The stored key.
        owner: The explanation for the user or group the key acts for.
        now: Current time, timezone-aware UTC.

    Returns:
        ``owner`` for a live key, else a refusal with ``KEY_NOT_LIVE``.
    """
    if key.revoked_at is None and key.expires_at > now:
        return owner
    return AccessExplanation(
        allowed=False, grant_id=None, reason=DenyReason.KEY_NOT_LIVE, labels=owner.labels
    )
