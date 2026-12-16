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


def key_explanation(
    key: KeyRecord, owner: AccessExplanation, *, environment: str, now: datetime
) -> AccessExplanation:
    """Explain a key: one this server refuses reads nothing, any other what its owner reads.

    This server refuses a key that is revoked, expired or issued for another environment.

    Args:
        key: The stored key.
        owner: The explanation for the user or group the key acts for.
        environment: Environment this server runs in.
        now: Current time, timezone-aware UTC.

    Returns:
        ``owner`` for a key this server accepts, else a refusal with ``KEY_NOT_LIVE``.
    """
    if key.revoked_at is None and key.expires_at > now and key.environment == environment:
        return owner
    return AccessExplanation(
        allowed=False, grant_id=None, reason=DenyReason.KEY_NOT_LIVE, labels=owner.labels
    )
