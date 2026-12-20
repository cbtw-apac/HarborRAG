"""Public projections of stored memories, conversations and messages.

Provenance, the session and messages a fact came from, is part of the projection, so a
user can learn why a memory exists and the erasure endpoints stay verifiable. Owner fields
are never projected, because echoing the isolation key back would invite callers to send it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from harborrag_core.security.citation_links import safe_citation_uri

from .messages import answer_withheld

if TYPE_CHECKING:
    from datetime import datetime

    from harborrag_core.ports.conversation import ConversationMessage, ConversationSummaryRow
    from harborrag_core.ports.memory import Memory


def _isoformat(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def memory_data(memory: Memory) -> dict[str, object]:
    """Project one stored memory as the API returns it."""
    return {
        "memory_id": memory.memory_id,
        "scope": memory.scope.value,
        "memory_type": memory.memory_type.value,
        "content": memory.content,
        "importance": memory.importance,
        "valid_from": _isoformat(memory.valid_from),
        "invalid_at": _isoformat(memory.invalid_at),
        "superseded_by": memory.superseded_by,
        "source_session_id": memory.source_session_id,
        "source_message_ids": list(memory.source_message_ids),
        "entity_ids": list(memory.entity_ids),
        "created_at": _isoformat(memory.created_at),
        "updated_at": _isoformat(memory.updated_at),
    }


def conversation_summary_data(row: ConversationSummaryRow) -> dict[str, object]:
    """Project one conversation as the explorer ``Session``; an untitled one has title ``""``."""
    return {
        "session_id": row.session_id,
        "title": row.title or "",
        "project_id": row.project_id,
        "profile_id": None,
        "message_count": row.message_count,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _citation(position: int, item: dict[str, object]) -> dict[str, object]:
    """Project one stored citation as the explorer ``Citation``.

    Answers written before the explorer contract stored ``document_title`` and no ``n``,
    ``snippet``, ``url`` or ``page``. They read back numbered by position with an empty
    snippet. The stored ``url`` passes ``safe_citation_uri`` again, so a row its writer did
    not sanitize shows no query, signature or credential.
    """
    n = item.get("n")
    page = item.get("page")
    document_version_id = item.get("document_version_id")
    document_kind = item.get("document_kind")
    section_path = item.get("section_path")
    source_item_id = item.get("source_item_id")
    return {
        "n": n if isinstance(n, int) and not isinstance(n, bool) and n >= 1 else position,
        "chunk_id": str(item.get("chunk_id", "")),
        "document_id": str(item.get("document_id", "")),
        "title": str(item.get("title") or item.get("document_title") or ""),
        "snippet": str(item.get("snippet") or ""),
        "url": safe_citation_uri(item.get("url")),
        "page": page if isinstance(page, int) and not isinstance(page, bool) else None,
        "document_version_id": document_version_id
        if isinstance(document_version_id, str)
        else None,
        "document_kind": document_kind if isinstance(document_kind, str) else None,
        "section_path": [heading for heading in section_path if isinstance(heading, str)]
        if isinstance(section_path, list)
        else [],
        "source_item_id": source_item_id if isinstance(source_item_id, str) else None,
    }


def _citations(raw: str | None) -> list[dict[str, object]]:
    """Decode a stored citation payload, tolerating anything unparseable.

    The column is opaque text written by an earlier turn. A row that predates the current
    shape, or was edited by hand, reads back as no citations instead of failing the history
    read with a 500.
    """
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    items = [item for item in parsed if isinstance(item, dict)]
    return [_citation(position, item) for position, item in enumerate(items, start=1)]


def conversation_message_data(
    message: ConversationMessage, *, session_id: str, reader_fingerprint: str
) -> dict[str, object]:
    """Project one stored message as the explorer ``Message``.

    Only an assistant answer carries ``mode``, ``citations``, ``trace_id`` and
    ``feedback``. A user message reads ``None``, ``[]``, ``None`` and ``None``. An answer
    stored under another scope fingerprint than the reader's, or under none, is redacted.
    Its ``content`` is empty, it has no citations and ``redacted`` is true. The user's own
    questions are never redacted.

    Args:
        message: The stored message.
        session_id: The session it belongs to.
        reader_fingerprint: ``caller_scope_fingerprint`` of the reader now.

    Returns:
        The message's fields, ``redacted`` included.
    """
    answer = message.role == "assistant"
    redacted = answer_withheld(message, reader_fingerprint)
    return {
        "message_id": message.message_id,
        "session_id": session_id,
        "role": message.role,
        "content": "" if redacted else message.content,
        "mode": message.mode if answer else None,
        "citations": _citations(message.citations_json) if answer and not redacted else [],
        "trace_id": message.trace_id if answer else None,
        "feedback": message.feedback if answer else None,
        "created_at": message.created_at.isoformat(),
        "redacted": redacted,
    }
