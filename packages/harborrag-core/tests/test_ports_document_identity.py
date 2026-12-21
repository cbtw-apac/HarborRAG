"""Contract coverage for the document identity lookup port, through a fake table."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import pytest

from harborrag_core.domain.document_ref import (
    DocumentIdentity,
    DocumentRef,
    DocumentRefDraft,
    complete_ref,
)
from harborrag_core.ports.document_identity import DocumentIdentityLookup

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@dataclass(frozen=True)
class _Row:
    tenant_id: str
    identity: DocumentIdentity


class FakeDocumentIdentityLookup:
    """In-memory document table that follows the port's tenant and connection rules."""

    def __init__(self, *rows: _Row) -> None:
        self._rows = rows

    async def document_identities(
        self,
        tenant_id: str,
        document_ids: Sequence[str],
        parent_source_keys: Sequence[str] = (),
    ) -> Mapping[str, DocumentIdentity]:
        visible = [row.identity for row in self._rows if row.tenant_id == tenant_id]
        return {
            item.document_id: replace(
                item,
                source_item_to_document={
                    parent.source_item_id: parent.document_id
                    for parent in visible
                    if parent.connection_id == item.connection_id
                    and parent.source_item_id in parent_source_keys
                },
            )
            for item in visible
            if item.document_id in document_ids
        }


def _row(
    document_id: str, source_item_id: str, *, tenant: str = "ACME", connection: str = "conn_1"
) -> _Row:
    return _Row(
        tenant,
        DocumentIdentity(
            document_id=document_id,
            connector_type="jira",
            connection_id=connection,
            source_scope_id="scope_1",
            source_item_id=source_item_id,
        ),
    )


def _draft(parent_source_key: str | None = None, **values: Any) -> DocumentRefDraft:
    return DocumentRefDraft(DocumentRef("doc_child", "dv_1", **values), parent_source_key)


async def test_the_fake_satisfies_the_port() -> None:
    assert isinstance(FakeDocumentIdentityLookup(), DocumentIdentityLookup)
    assert not isinstance(object(), DocumentIdentityLookup)


async def test_unknown_and_foreign_documents_are_absent_and_leave_the_ref_unchanged() -> None:
    lookup = FakeDocumentIdentityLookup(_row("doc_child", "A-1", tenant="OTHER"))
    found = await lookup.document_identities("ACME", ["doc_child", "doc_unknown"])
    assert found == {}

    draft = _draft("P-1", title="Kept")
    assert complete_ref(draft, found.get("doc_child")) == draft.ref


async def test_a_requested_parent_maps_to_its_document() -> None:
    lookup = FakeDocumentIdentityLookup(_row("doc_child", "A-1"), _row("doc_parent", "P-1"))
    found = await lookup.document_identities("ACME", ["doc_child"], ["P-1"])
    assert set(found) == {"doc_child"}
    assert found["doc_child"].source_item_to_document == {"P-1": "doc_parent"}
    assert complete_ref(_draft("P-1"), found["doc_child"]).parent_document_id == "doc_parent"


async def test_a_parent_of_another_connection_or_tenant_is_not_mapped() -> None:
    lookup = FakeDocumentIdentityLookup(
        _row("doc_child", "A-1"),
        _row("doc_elsewhere", "P-1", connection="conn_2"),
        _row("doc_foreign", "P-1", tenant="OTHER"),
    )
    found = await lookup.document_identities("ACME", ["doc_child"], ["P-1"])
    assert found["doc_child"].source_item_to_document == {}
    assert complete_ref(_draft("P-1"), found["doc_child"]).parent_document_id is None


async def test_completion_fills_gaps_from_the_identity() -> None:
    lookup = FakeDocumentIdentityLookup(_row("doc_child", "A-1"))
    found = await lookup.document_identities("ACME", ["doc_child"])
    ref = complete_ref(_draft(), found["doc_child"])
    assert (ref.source_type, ref.connection_id, ref.project_id, ref.source_key) == (
        "jira",
        "conn_1",
        "scope_1",
        "A-1",
    )
    assert ref.parent_document_id is None


async def test_completion_preserves_every_payload_value() -> None:
    lookup = FakeDocumentIdentityLookup(_row("doc_child", "A-1"), _row("doc_parent", "P-1"))
    found = await lookup.document_identities("ACME", ["doc_child"], ["P-1"])
    draft = _draft(
        "P-1",
        source_key="payload_key",
        source_type="payload_type",
        connection_id="payload_connection",
        project_id="payload_project",
        parent_document_id="payload_parent",
    )
    assert complete_ref(draft, found["doc_child"]) == draft.ref
