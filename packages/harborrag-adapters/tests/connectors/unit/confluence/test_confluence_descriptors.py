from __future__ import annotations

import pytest
from confluence_test_helpers import (
    CLOUD_BASE,
    CloudPageOptions,
    FakeConfluenceClient,
    add_cloud_page,
    cloud_config,
    cloud_hit,
    full_content,
)

from harborrag_adapters.connectors.confluence import ConfluenceConnector
from harborrag_adapters.connectors.exceptions import DocumentProcessingError
from harborrag_core.chunking import RelationType
from harborrag_core.domain.source import SourceRecord
from harborrag_core.ingestion.connector_contracts import ConnectorQuery


def _register_rejected_attachment_page(
    client: FakeConfluenceClient, content_id: str, attachment_id: str
) -> None:
    # Registered twice: the generic BaseConnector.discover_page pagination
    # fallback replays discover() from scratch for every page, including the
    # trailing call that only probes whether another page exists.
    add_cloud_page(client, content_id, f"Page {content_id}")
    add_cloud_page(client, content_id, f"Page {content_id}")
    client.add(f"v2:pages/{content_id}/footer-comments", {"results": [], "_links": {}})
    client.add(f"v2:pages/{content_id}/inline-comments", {"results": [], "_links": {}})
    client.add(
        f"v2:pages/{content_id}/attachments",
        {
            "results": [
                {
                    "id": attachment_id,
                    "title": "runbook.yml",
                    "mediaType": "application/x-yaml",
                    "fileSize": 7,
                    "downloadLink": f"/download/attachments/{content_id}/runbook.yml",
                    "version": {"number": 4},
                }
            ],
            "_links": {},
        },
    )


def test_discover_page_probing_for_more_does_not_drop_earlier_pages_skips() -> None:
    """A full page's skips must survive the follow-up ``discover_page`` probe.

    ``ConfluenceConnector.discover_page`` falls back to ``BaseConnector``'s
    generic pagination for explicit content IDs, which replays ``discover()``
    from scratch for *every* page -- including the trailing call that only
    checks whether another page exists. If ``discover()`` reset the skip
    report on every call, that trailing probe would wipe out the skips
    ``describe()`` recorded for the page just returned, even though the probe
    itself found nothing to skip.
    """
    client = FakeConfluenceClient()
    _register_rejected_attachment_page(client, "1", "a1")
    _register_rejected_attachment_page(client, "2", "a2")
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True, allowed_extensions=["md"]),
        client=client,
    )
    query = ConnectorQuery(filters={"content_ids": ["1", "2"]})

    page = connector.discover_page(query, cursor=None, page_size=2)
    for record in page.records:
        connector.describe(record)
    assert page.next_cursor is not None
    connector.discover_page(query, cursor=page.next_cursor, page_size=2)

    assert {skip.item_id for skip in connector.skipped} == {"a1", "a2"}


def test_describe_counts_a_rejected_attachment_as_skipped_with_a_reason() -> None:
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One", CloudPageOptions(ancestors=["0"]))
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [], "_links": {}},
    )
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [
                {
                    "id": "a1",
                    "title": "runbook.yml",
                    "mediaType": "application/x-yaml",
                    "fileSize": 7,
                    "downloadLink": "/download/attachments/1/runbook.yml",
                    "version": {"number": 4},
                }
            ],
            "_links": {},
        },
    )
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True, allowed_extensions=["md"]),
        client=client,
    )
    record = SourceRecord(
        id="confluence://ENG/1",
        source_type="text/html",
        locator="1",
        metadata={"include_attachments": True},
    )

    descriptor = connector.describe(record)

    assert descriptor.bound_records == ()
    (skip,) = connector.skipped
    assert skip.item_id == "a1"
    assert skip.reason == "unsupported_extension"


def test_describe_dispatches_attachment_without_downloading_it() -> None:
    client = FakeConfluenceClient()
    attachment_url = f"{CLOUD_BASE}/download/attachments/1/runbook.md"
    add_cloud_page(client, "1", "Page One", CloudPageOptions(ancestors=["0"]))
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [{"id": "c1", "version": {"number": 2}}], "_links": {}},
    )
    client.add("v2:footer-comments/c1/children", {"results": [], "_links": {}})
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [
                {
                    "id": "a1",
                    "title": "runbook.md",
                    "mediaType": "text/markdown",
                    "fileSize": 7,
                    "downloadLink": "/download/attachments/1/runbook.md",
                    "version": {"number": 4},
                }
            ],
            "_links": {},
        },
    )
    client.downloads[attachment_url] = b"runbook"
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True),
        client=client,
    )
    record = SourceRecord(
        id="confluence://ENG/1",
        source_type="text/html",
        locator="1",
        metadata={"include_attachments": True},
    )

    descriptor = connector.describe(record)

    assert descriptor.source.metadata["defer_attachments"] is True
    assert len(descriptor.bound_records) == 1
    assert descriptor.admission.comments[0].source_version == "2"
    assert {relation.relation_type for relation in descriptor.admission.relations} == {
        RelationType.CHILD_OF,
        RelationType.HAS_ATTACHMENT,
    }
    attachment = connector.load(descriptor.bound_records[0])
    assert attachment.content == b"runbook"
    assert attachment.metadata["parent_source_item_id"] == record.id


def test_describe_reads_only_comment_identities_and_versions() -> None:
    """Admission compares versions, so bodies, creators and edit history are not requested."""
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    edited = {"number": 2, "authorId": "editor-1", "createdAt": "2024-06-01T00:00:00.000Z"}
    reply = {"number": 1, "authorId": "replier-1", "createdAt": "2024-06-02T00:00:00.000Z"}
    client.add("v2:pages/1/footer-comments", {"results": [{"id": "c1", "version": edited}]})
    client.add("v2:footer-comments/c1/children", {"results": [{"id": "c2", "version": reply}]})
    client.add("v2:footer-comments/c2/children", {"results": []})
    client.add("v2:pages/1/inline-comments", {"results": []})
    connector = ConfluenceConnector(cloud_config(include_comments=True), client=client)

    descriptor = connector.describe(
        SourceRecord(id="confluence://ENG/1", source_type="text/html", locator="1")
    )

    assert [
        (comment.source_item_id, comment.source_version)
        for comment in descriptor.admission.comments
    ] == [("c1", "2"), ("c2", "1")]
    assert [(endpoint, params) for endpoint, params in client.calls if "comments" in endpoint] == [
        ("v2:pages/1/footer-comments", {"limit": 2}),
        ("v2:footer-comments/c1/children", {"limit": 2}),
        ("v2:footer-comments/c2/children", {"limit": 2}),
        ("v2:pages/1/inline-comments", {"limit": 2}),
    ]


def test_describe_reuses_descriptor_fields_returned_by_search() -> None:
    client = FakeConfluenceClient()
    client.add(
        "search",
        {"results": [cloud_hit(full_content())], "_links": {}},
    )
    connector = ConfluenceConnector(cloud_config(), client=client)

    record = next(connector.discover())
    descriptor = connector.describe(record)

    assert descriptor.admission.source_version == "3"
    assert [endpoint for endpoint, _ in client.calls if endpoint != "user/current"] == ["search"]
    assert "_confluence_discovery_descriptor" not in descriptor.source.metadata


def test_describe_rejects_content_outside_configured_space() -> None:
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One", CloudPageOptions(space_id="other-space-id"))
    connector = ConfluenceConnector(cloud_config(), client=client)

    with pytest.raises(DocumentProcessingError, match="outside configured space"):
        connector.describe(
            SourceRecord(id="confluence://ENG/1", source_type="text/html", locator="1")
        )


def test_describe_rejects_cached_descriptor_content_outside_configured_space() -> None:
    content = full_content()
    content["space"] = {"key": "OTHER"}
    connector = ConfluenceConnector(cloud_config(), client=FakeConfluenceClient())

    with pytest.raises(DocumentProcessingError, match="outside configured space"):
        connector.describe(
            SourceRecord(
                id="confluence://ENG/1",
                source_type="text/html",
                locator="1",
                metadata={"_confluence_discovery_descriptor": content},
            )
        )


def test_describe_respects_record_attachment_and_comment_flags() -> None:
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True),
        client=client,
    )

    descriptor = connector.describe(
        SourceRecord(
            id="confluence://ENG/1",
            source_type="text/html",
            locator="1",
            metadata={"include_comments": False, "include_attachments": False},
        )
    )

    assert descriptor.admission.comments == ()
    assert descriptor.admission.attachments == ()
    assert descriptor.bound_records == ()
    # describe() never reads the child list -- only load() does -- so the
    # lightweight descriptor fetch skips paginating it entirely.
    assert [endpoint for endpoint, _ in client.calls] == [
        "v2:pages/1",
        "v2:pages/1/ancestors",
        "v2:pages/1/labels",
        "v2:spaces",
    ]
