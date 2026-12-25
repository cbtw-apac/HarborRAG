"""One rule decides which stored answers a reader may see, whoever reads them."""

from __future__ import annotations

import json
from collections.abc import Collection

import pytest

from harborrag_core.ports.conversation import ConversationTurn
from harborrag_core.schemas.ids import DocumentId, TenantId
from harborrag_core.security.context import AccessScope
from harborrag_runtime.memory.messages import AnswerReader

pytestmark = [pytest.mark.unit, pytest.mark.acl]

SCOPE = AccessScope.whole_tenant(TenantId("ACME"))
OTHER_FINGERPRINT = "b2" * 32
READABLE = DocumentId("document-1")
REMOVED = DocumentId("document-removed")


class _Lookup:
    """A document lookup that knows only ``READABLE`` and keeps each call it gets."""

    def __init__(self) -> None:
        self.calls: list[tuple[AccessScope, frozenset[DocumentId]]] = []

    async def __call__(
        self, scope: AccessScope, document_ids: Collection[DocumentId]
    ) -> frozenset[DocumentId]:
        """Keep the call and return the readable documents among ``document_ids``."""
        self.calls.append((scope, frozenset(document_ids)))
        return frozenset(document_ids) & {READABLE}


def _answer(
    name: str, *cited: DocumentId, fingerprint: str | None = SCOPE.fingerprint()
) -> ConversationTurn:
    """Return an answer stored under ``fingerprint`` that cites ``cited``."""
    citations = [{"n": n, "document_id": document} for n, document in enumerate(cited, start=1)]
    return ConversationTurn("question", name, fingerprint, citations_json=json.dumps(citations))


@pytest.mark.asyncio
async def test_answers_made_under_other_access_or_citing_an_unreadable_document_are_withheld() -> (
    None
):
    """One unreadable citation withholds an answer, and all documents are looked up at once.

    An answer made under other access, or before access control, is withheld without a
    lookup of what it cites.

    Mutants killed: an answer shown when any of its documents is readable; one lookup per
    answer; the documents of an answer that is withheld anyway looked up too.
    """
    lookup = _Lookup()
    shown = _answer("cites a readable document", READABLE)
    uncited = _answer("cites nothing")
    removed = _answer("cites a removed document too", READABLE, REMOVED)
    other = _answer("other access", DocumentId("document-other"), fingerprint=OTHER_FINGERPRINT)
    legacy = _answer("before access control", DocumentId("document-old"), fingerprint=None)

    withheld = await AnswerReader(SCOPE, lookup).withheld((shown, uncited, removed, other, legacy))

    assert withheld == {removed, other, legacy}
    assert lookup.calls == [(SCOPE, frozenset({READABLE, REMOVED}))]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "citations",
    [None, "not json", '{"n": 1}', "[1]", '[{"n": 1}]', '[{"n": 1, "document_id": ""}]'],
    ids=["missing", "not_json", "not_a_list", "not_an_object", "no_document", "blank_document"],
)
async def test_an_answer_that_does_not_tell_what_it_cites_is_withheld(
    citations: str | None,
) -> None:
    """An answer whose citations are missing or unreadable cannot be checked, so it is kept back.

    Every answer is stored with a list, an empty one when it cites nothing. A missing list
    comes from a conversation store that does not pass it on.

    Mutant killed: missing or unreadable citations taken for none, which shows the answer
    unchecked.
    """
    answer = ConversationTurn("question", "answer", SCOPE.fingerprint(), citations_json=citations)

    assert await AnswerReader(SCOPE, _Lookup()).withheld([answer]) == {answer}
