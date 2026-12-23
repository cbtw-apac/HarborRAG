"""Unit tests for Confluence connector document loading."""

from __future__ import annotations

import logging

import pytest
from confluence_test_helpers import (
    CLOUD_BASE,
    FakeAttachmentParser,
    FakeConfluenceClient,
    add_cloud_page,
    cloud_config,
    dc_config,
    full_content,
)

from harborrag_adapters.connectors.confluence import ConfluenceConnector
from harborrag_adapters.connectors.exceptions import DocumentProcessingError
from harborrag_core.domain.source import SourceRecord

pytestmark = [pytest.mark.unit, pytest.mark.graybox]


def test_load_builds_raw_document_metadata_comments_and_attachments(caplog):
    client = FakeConfluenceClient()
    add_cloud_page(
        client, "1", "Page One", ancestors=["0"], children=["9"], body="<p>Hello <b>World</b></p>"
    )
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [{"id": "c1", "body": {"storage": {"value": "<p>Nice</p>"}}}], "_links": {}},
    )
    client.add("v2:pages/1/inline-comments", {"results": [], "_links": {}})
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [
                {
                    "id": "a1",
                    "title": "notes.md",
                    "mediaType": "text/markdown",
                    "fileSize": 12,
                    "downloadLink": "/download/a1",
                }
            ],
            "_links": {},
        },
    )
    client.downloads[f"{CLOUD_BASE}/download/a1"] = b"# Notes"
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True),
        client=client,
        parser=FakeAttachmentParser(),
    )

    with caplog.at_level(logging.INFO, logger="harborrag.adapters.connectors.confluence"):
        document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    assert document.id == "confluence://ENG/1"
    assert document.content_type == "text/html"
    assert document.content == "<p>Hello <b>World</b></p>"
    assert document.source == f"{CLOUD_BASE}/spaces/ENG/pages/1"
    assert document.metadata["source_system"] == "confluence"
    assert document.metadata["metadata_schema_version"] == 1
    assert document.metadata["record_id"] == "1"
    assert document.metadata["title"] == "Page One"
    # Cloud's v2 page endpoints carry no author display name or ancestor/child
    # titles (only account IDs and bare IDs) -- v1's history/ancestors/children
    # expansions are gone, so these degrade to unset/untitled rather than erroring.
    assert document.metadata["author"] is None
    assert document.metadata["breadcrumb"] == []
    assert document.metadata["children"] == [{"id": "9", "title": "", "type": "page"}]
    assert document.metadata["comments"][0]["id"] == "c1"
    processed_attachments = [
        attachment
        for attachment in document.metadata["attachments"]
        if attachment["status"] == "processed"
    ]
    assert len(processed_attachments) == 1
    assert document.metadata["attachments"][0]["text"] == "parsed:notes.md"
    assert "attachments_summary" not in document.metadata
    assert "breadcrumb_text" not in document.metadata
    assert "canonical_url" not in document.metadata
    assert "display_url" not in document.metadata
    assert "Confluence content loaded content_id=1 comments=1 attachments=1" in caplog.text


def test_load_skips_cross_origin_attachment_download_urls():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [
                {
                    "id": "a1",
                    "title": "notes.md",
                    "mediaType": "text/markdown",
                    "fileSize": 12,
                    "downloadLink": "https://evil.example/notes.md",
                }
            ],
            "_links": {},
        },
    )
    connector = ConfluenceConnector(
        cloud_config(include_attachments=True),
        client=client,
        parser=FakeAttachmentParser(),
    )

    document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    skipped_attachments = [
        attachment
        for attachment in document.metadata["attachments"]
        if attachment["status"] == "skipped"
    ]
    assert len(skipped_attachments) == 1
    assert "outside trusted origin" in document.metadata["attachments"][0]["reason"]


def test_load_truncates_comments_over_configured_limit():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    client.add(
        "v2:pages/1/footer-comments",
        {"results": [{"id": "c1"}, {"id": "c2"}], "_links": {}},
    )
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, max_comments=1),
        client=client,
    )

    document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    assert [comment["id"] for comment in document.metadata["comments"]] == ["c1"]


def test_load_truncates_attachments_over_configured_limit():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    client.add(
        "v2:pages/1/attachments",
        {
            "results": [{"id": "a1", "title": "one.md"}, {"id": "a2", "title": "two.md"}],
            "_links": {},
        },
    )
    connector = ConfluenceConnector(
        cloud_config(include_attachments=True, max_attachments=1),
        client=client,
        parser=FakeAttachmentParser(),
    )

    document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    assert len(document.metadata["attachments"]) == 1


def test_load_keeps_every_child_in_children_metadata():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One", children=["9", "10"])
    connector = ConfluenceConnector(cloud_config(), client=client)

    document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    assert document.metadata["children"] == [
        {"id": "9", "title": "", "type": "page"},
        {"id": "10", "title": "", "type": "page"},
    ]


def test_load_fetches_every_page_of_children_metadata():
    # v2's children endpoint is already fully paginated by _paginate_v2 before
    # _get_content_v2 returns, so complete_children (built for v1's
    # first-page-only expansion) sees a complete list with nothing left to fetch.
    client = FakeConfluenceClient()
    client.add(
        "v2:pages/1/children",
        {
            "results": [{"id": "9", "type": "page"}],
            "_links": {"next": "/wiki/api/v2/pages/1/children?cursor=tok"},
        },
        {"results": [{"id": "10", "type": "page"}], "_links": {}},
    )
    add_cloud_page(client, "1", "Page One")
    connector = ConfluenceConnector(cloud_config(), client=client)

    document = connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))

    assert document.metadata["children"] == [
        {"id": "9", "title": "", "type": "page"},
        {"id": "10", "title": "", "type": "page"},
    ]


def test_load_respects_record_comment_and_attachment_flags():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One")
    connector = ConfluenceConnector(
        cloud_config(include_comments=True, include_attachments=True),
        client=client,
        parser=FakeAttachmentParser(),
    )
    record = SourceRecord(
        "confluence://ENG/1",
        "text/html",
        "1",
        metadata={"include_comments": False, "include_attachments": False},
    )

    document = connector.load(record)

    assert document.metadata["comments"] == []
    assert document.metadata["attachments"] == []
    assert [endpoint for endpoint, _ in client.calls if endpoint != "user/current"] == [
        "v2:pages/1",
        "v2:pages/1/ancestors",
        "v2:pages/1/children",
        "v2:pages/1/labels",
        "v2:spaces",
    ]


def test_load_rejects_stale_attachment_record_when_attachments_disabled():
    connector = ConfluenceConnector(
        cloud_config(include_attachments=False),
        client=FakeConfluenceClient(),
    )
    record = SourceRecord(
        "confluence://ENG/1/attachments/a1",
        "text/markdown",
        "a1",
        metadata={"binding_kind": "ATTACHMENT"},
    )

    with pytest.raises(DocumentProcessingError, match="attachment loading is disabled"):
        connector.load(record)


def test_load_raises_on_missing_required_fields():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", None)
    connector = ConfluenceConnector(cloud_config(), client=client)

    with pytest.raises(DocumentProcessingError, match="title"):
        connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))


def test_load_raises_when_content_filtered_out_by_labels():
    client = FakeConfluenceClient()
    add_cloud_page(client, "1", "Page One", labels=["archived"])
    connector = ConfluenceConnector(cloud_config(exclude_labels=["archived"]), client=client)

    with pytest.raises(DocumentProcessingError, match="does not match content filters"):
        connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))


def test_load_raises_for_live_doc_content_even_when_content_types_is_page():
    # Live docs report type: "page" like ordinary pages -- only "subtype:
    # live" distinguishes them, which content_types (a CQL type filter)
    # cannot see. There's no supported way to opt into ingesting them.
    #
    # Data Center, not Cloud: Cloud's v2 page endpoint drops "subtype"
    # entirely, so this guard can only be exercised against Data Center's
    # unmigrated v1 ``content/{id}`` path.
    client = FakeConfluenceClient()
    content = full_content()
    content["subtype"] = "live"
    client.add("content/1", content)
    connector = ConfluenceConnector(dc_config(content_types=["page"]), client=client)

    with pytest.raises(DocumentProcessingError, match="does not match content filters"):
        connector.load(SourceRecord("confluence://ENG/1", "text/html", "1"))
