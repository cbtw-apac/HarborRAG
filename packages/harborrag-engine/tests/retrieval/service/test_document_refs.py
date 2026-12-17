"""Document references: fixed keys, payload-first values, one batched back-fill."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from harborrag_core.domain.document_ref import (
    DOCUMENT_REF_KEYS,
    DocumentIdentity,
    draft_from_chunk,
    draft_from_payload,
)
from harborrag_engine.retrieval.service.document_refs import DocumentRefResolver
from harborrag_engine.tools.document_ref_schema import DOCUMENT_REF_SCHEMA


class _Lookup:
    def __init__(self, identities: dict[str, DocumentIdentity]) -> None:
        self.identities = identities
        self.calls: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []

    async def document_identities(self, tenant_id, document_ids, parent_source_keys=()):
        self.calls.append((tenant_id, tuple(document_ids), tuple(parent_source_keys)))
        return {k: v for k, v in self.identities.items() if k in document_ids}


def _payload(index: int, **extra: object) -> dict[str, object]:
    return {
        "document_id": f"doc_{index}",
        "document_version_id": f"dv_{index}",
        "document_title": f"Title {index}",
        "connector_type": "jira",
        "source_scope_id": "scope_cpm",
        "source_item_id": f"CPM-{index}",
        **extra,
    }


def _identity(index: int, **extra: object) -> DocumentIdentity:
    return DocumentIdentity(
        document_id=f"doc_{index}",
        connector_type="jira",
        connection_id="conn_1",
        source_scope_id="scope_cpm",
        source_item_id=f"CPM-{index}",
        **extra,
    )


def test_serialized_reference_has_every_key_with_nulls() -> None:
    ref = draft_from_payload(_payload(1)).ref.to_dict()
    assert tuple(ref) == DOCUMENT_REF_KEYS
    assert ref["url"] is None
    assert ref["page"] is None
    assert set(ref) == set(DOCUMENT_REF_SCHEMA["required"])  # type: ignore[arg-type]


SIGNED_PAGE = "https://example.sharepoint.com/sites/a/Doc.aspx?sourcedoc=%7B1%7D&token=secret#x"
SAFE_PAGE = "https://example.sharepoint.com/sites/a/Doc.aspx?sourcedoc=%7B1%7D"


def _chunk(web_url: object) -> SimpleNamespace:
    return SimpleNamespace(
        document_id="doc_1",
        document_version_id="dv_1",
        document_kind=SimpleNamespace(value="sharepoint_file"),
        hierarchy=SimpleNamespace(document_title="Title 1", section_path=()),
        metadata={"web_url": web_url},
        source_item_id="item_1",
        connector_type=SimpleNamespace(value="sharepoint"),
        connection_id="conn_1",
        source_scope_id="scope_1",
        citation_locator=SimpleNamespace(page_start=None),
    )


@pytest.mark.parametrize(
    ("web_url", "expected"),
    [
        (SIGNED_PAGE, SAFE_PAGE),
        ("https://u:p@example.sharepoint.com/x", None),
        ("file:///srv/secret.docx", None),
        ("s3://artifacts/k", None),
    ],
)
def test_url_is_sanitized_by_both_constructors(web_url: str, expected: str | None) -> None:
    from_payload = draft_from_payload(_payload(1, web_url=web_url)).ref.url
    from_chunk = draft_from_chunk(_chunk(web_url)).ref.url
    assert from_payload == from_chunk == expected


@pytest.mark.asyncio
async def test_legacy_payloads_are_backfilled_with_one_lookup() -> None:
    lookup = _Lookup({f"doc_{i}": _identity(i) for i in range(20)})
    drafts = [draft_from_payload(_payload(i)) for i in range(20)]
    refs = await DocumentRefResolver(lookup).resolve("tenant_a", drafts)
    assert len(lookup.calls) == 1
    assert lookup.calls[0][0] == "tenant_a"
    assert all(ref.connection_id == "conn_1" for ref in refs)


@pytest.mark.asyncio
async def test_attachment_parent_is_resolved_in_the_same_lookup() -> None:
    lookup = _Lookup({"doc_2": _identity(2, source_item_to_document={"CPM-1": "doc_1"})})
    draft = draft_from_payload(
        _payload(2, document_kind="attachment", parent_source_item_id="CPM-1")
    )
    [ref] = await DocumentRefResolver(lookup).resolve("tenant_a", [draft])
    assert ref.parent_document_id == "doc_1"
    assert len(lookup.calls) == 1


@pytest.mark.asyncio
async def test_complete_payload_needs_no_lookup_and_payload_wins() -> None:
    lookup = _Lookup({"doc_1": _identity(1)})
    payload = _payload(1, document_kind="jira_issue", connection_id="conn_payload")
    [ref] = await DocumentRefResolver(lookup).resolve("tenant_a", [draft_from_payload(payload)])
    assert lookup.calls == []
    assert ref.connection_id == "conn_payload"


@pytest.mark.asyncio
async def test_other_tenants_document_stays_unfilled() -> None:
    lookup = _Lookup({})  # the tenant-scoped query returns nothing for foreign ids
    [ref] = await DocumentRefResolver(lookup).resolve("tenant_a", [draft_from_payload(_payload(9))])
    assert ref.connection_id is None


@pytest.mark.asyncio
async def test_failed_lookup_degrades_to_nulls() -> None:
    class _Broken:
        async def document_identities(self, *args, **kwargs):
            raise RuntimeError("db down")

    [ref] = await DocumentRefResolver(_Broken()).resolve("t", [draft_from_payload(_payload(1))])
    assert ref.document_id == "doc_1"
    assert ref.connection_id is None
