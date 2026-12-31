"""Read optional provenance out of a vector payload.

Separate from ``validation`` because these never fail a turn: a chunk
written before a field was surfaced projects it empty rather than making
the whole result unusable.
"""

from __future__ import annotations

from collections.abc import Mapping

from harborrag_core.domain.document_ref import normalize_section_path


def optional_text(payload: Mapping[str, object], key: str) -> str:
    """Return a payload string, or empty when absent -- never a missing key."""
    value = payload.get(key)
    return value.strip() if isinstance(value, str) else ""


def section_path(payload: Mapping[str, object]) -> list[str]:
    """Return the same headings as the document reference, in the metadata list format."""
    return list(normalize_section_path(payload.get("section_path")))
