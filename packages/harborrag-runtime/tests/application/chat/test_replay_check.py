"""A stored completion is replayed only while its caller can read what it cites."""

from __future__ import annotations

import json
from collections.abc import Collection

import pytest

from harborrag_core.contracts.errors import HarborValidationError
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security.context import AccessScope
from harborrag_runtime.application.chat.replay import check_replay
from harborrag_runtime.memory.messages import AnswerReader

pytestmark = [pytest.mark.unit, pytest.mark.acl]

READABLE = "document-1"


async def _lookup(
    scope: AccessScope, document_ids: Collection[DocumentId]
) -> frozenset[DocumentId]:
    """Return ``READABLE`` if it is asked about."""
    return frozenset(document_ids) & {DocumentId(READABLE)}


READER = AnswerReader(AccessScope.whole_tenant(TenantId("ACME")), _lookup)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "citations",
    [
        [{"n": 1, "document_id": READABLE}, {"n": 2, "document_id": "document-removed"}],
        [{"n": 1, "document_id": ""}],
        [{"n": 1}],
        "not a list",
    ],
    ids=["removed_document", "blank_document", "no_document", "not_a_list"],
)
async def test_a_completion_is_not_replayed_unless_every_cited_document_is_readable(
    citations: object,
) -> None:
    """One unreadable document refuses the replay, and so do citations that do not tell.

    Mutants killed: a replay allowed when any cited document is readable; citations that
    cannot be read taken for none.
    """
    with pytest.raises(HarborValidationError) as refused:
        await check_replay(json.dumps({"answer": "Answer", "citations": citations}), READER)

    assert refused.value.details == {"field": "Idempotency-Key"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"answer": "Answer", "citations": [{"n": 1, "document_id": READABLE}]},
        {"answer": "Answer", "citations": []},
        {"message": {"role": "assistant", "content": "Answer"}},
    ],
    ids=["readable_document", "cites_nothing", "older_format"],
)
async def test_a_completion_passes_when_nothing_it_cites_is_unreadable(
    body: dict[str, object],
) -> None:
    """A completion whose documents are readable passes, and so does one that cites nothing.

    A body in an older format names no citations. It is left to the transport, which refuses
    the format.
    """
    await check_replay(json.dumps(body), READER)
