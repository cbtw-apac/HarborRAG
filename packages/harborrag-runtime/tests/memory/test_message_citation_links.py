"""A stored answer's citation links read back only as safe source pages."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from harborrag_core.ports.conversation import ConversationMessage
from harborrag_runtime.memory.presenters import conversation_message_data

pytestmark = [pytest.mark.unit, pytest.mark.acl]

FINGERPRINT = "a1" * 32
"""The reader's scope fingerprint now, which the stored answer was also made under."""
SIGNED_URL = "https://minio.example.test/artifacts/k?X-Amz-Signature=abc&X-Amz-Credential=c"
SAFE_URL = "https://jira.example.test/browse/DEMO-1"


def _answer_citing(*urls: str) -> ConversationMessage:
    """Return an answer stored under ``FINGERPRINT`` that cites one passage per URL."""
    citations = [
        {"n": n, "chunk_id": f"chunk-{n}", "document_id": "document-1", "url": url}
        for n, url in enumerate(urls, start=1)
    ]
    return ConversationMessage(
        "msg_answer",
        "assistant",
        "Alpha depends on Beta [1].",
        datetime(2026, 1, 1, tzinfo=UTC),
        citations_json=json.dumps(citations),
        access_fingerprint=FINGERPRINT,
    )


def test_history_citation_links_pass_the_safe_link_rule_on_read() -> None:
    """A stored signed, ``s3://`` or ``file://`` link reads back stripped or left out.

    Rows written since safe citation links are already clean, so this guards a row its
    writer did not sanitize. A safe page reads back unchanged.

    Mutant killed: the presenter passing the stored ``url`` through, such as
    ``"url": url if isinstance(url, str) else None``.
    """
    message = _answer_citing(SIGNED_URL, "s3://artifacts/k", "file:///srv/k.pdf", SAFE_URL)

    data = conversation_message_data(
        message, session_id="session-1", reader_fingerprint=FINGERPRINT
    )

    citations = data["citations"]
    assert isinstance(citations, list)
    assert [citation["url"] for citation in citations] == [
        "https://minio.example.test/artifacts/k",
        None,
        None,
        SAFE_URL,
    ]
