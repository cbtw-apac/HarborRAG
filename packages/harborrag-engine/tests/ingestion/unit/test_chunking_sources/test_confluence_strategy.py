from harborrag_adapters.connectors.confluence.normalization import ConfluencePageNormalizer
from harborrag_core.chunking import ChunkKind
from harborrag_core.domain.element import DocumentElement

from ..chunking_helpers import make_document, make_profile, make_request, make_service


def test_confluence_strategy_preserves_page_and_section_metadata() -> None:
    profile = make_profile(
        name="confluence",
        strategy="confluence",
        target=20,
        maximum=25,
    )
    document = make_document(
        [
            DocumentElement("h1", "heading", "Install", {"level": 1}),
            DocumentElement("p1", "paragraph", "Run setup"),
            DocumentElement("code-1", "code", "make install"),
        ],
        source="confluence",
        record_id="page-42",
        extra={
            "page_id": "page-42",
            "space_key": "DOCS",
            "breadcrumb": ["Home", "Documentation"],
        },
    )

    result = make_service(profile).chunk(make_request(document))

    assert [record.content for record in result.chunks] == ["Run setup", "make install"]
    assert all(record.metadata["page_id"] == "page-42" for record in result.chunks)
    assert all(record.hierarchy.section_path == ("Install",) for record in result.chunks)
    assert result.chunks[0].hierarchy.parent_title == "Documentation"
    assert result.chunks[1].chunk_kind == ChunkKind.CODE


def test_confluence_comments_and_tabs_remain_independent_evidence_units() -> None:
    profile = make_profile(
        name="confluence",
        strategy="confluence",
        minimum=80,
        target=160,
        maximum=200,
    )
    document = make_document(
        [
            DocumentElement("h1", "heading", "Limits", {"level": 1}),
            DocumentElement(
                "tab-evidence",
                "paragraph",
                "Production uses four workers.",
                {
                    "section_path": ("Limits", "Workers"),
                    "tab_path": ("Production",),
                },
            ),
            DocumentElement(
                "fallback",
                "paragraph",
                "Fallback outside the tab.",
                {"section_path": ("Limits",), "tab_path": ()},
            ),
            DocumentElement("comments", "heading", "Comments", {"level": 1}),
            DocumentElement(
                "comment-1",
                "paragraph",
                "First comment.",
                {"role": "confluence.comment", "comment_id": "comment-1"},
            ),
            DocumentElement(
                "comment-2",
                "paragraph",
                "Reply comment.",
                {"role": "confluence.comment", "comment_id": "comment-2"},
            ),
        ],
        source="confluence",
        record_id="page-42",
        extra={"page_id": "page-42"},
    )

    result = make_service(profile).chunk(make_request(document))

    assert [record.content for record in result.chunks] == [
        "Production uses four workers.",
        "Fallback outside the tab.",
        "First comment.",
        "Reply comment.",
    ]
    assert result.chunks[0].hierarchy.section_path == (
        "Limits",
        "Production",
        "Workers",
    )
    assert result.chunks[1].hierarchy.section_path == ("Limits",)
    assert all(record.chunk_kind == ChunkKind.COMMENT for record in result.chunks[2:])


def test_confluence_text_chunks_carry_page_owner_and_contributors() -> None:
    profile = make_profile(
        name="confluence",
        strategy="confluence",
        target=20,
        maximum=25,
    )
    document = make_document(
        [
            DocumentElement("h1", "heading", "Install", {"level": 1}),
            DocumentElement("p1", "paragraph", "Run setup"),
            DocumentElement("code-1", "code", "make install"),
        ],
        source="confluence",
        record_id="page-42",
        extra={
            "page_id": "page-42",
            "page_owner": "Ada Lovelace",
            "page_contributors": ["Ada Lovelace", "Grace Hopper"],
        },
    )

    result = make_service(profile).chunk(make_request(document))

    text, code = result.chunks
    assert text.chunk_kind == ChunkKind.TEXT
    assert text.metadata["page_owner"] == "Ada Lovelace"
    assert text.metadata["page_contributors"] == ("Ada Lovelace", "Grace Hopper")
    assert code.chunk_kind == ChunkKind.CODE
    assert code.metadata["page_owner"] == "Ada Lovelace"
    assert code.metadata["page_contributors"] == ("Ada Lovelace", "Grace Hopper")
    assert "owner" not in text.metadata
    assert "contributors" not in text.metadata


def test_confluence_text_chunks_without_people_get_empty_contributors() -> None:
    profile = make_profile(
        name="confluence",
        strategy="confluence",
        target=20,
        maximum=25,
    )
    document = make_document(
        [DocumentElement("p1", "paragraph", "Run setup")],
        source="confluence",
        record_id="page-7",
        extra={"page_id": "page-7"},
    )

    result = make_service(profile).chunk(make_request(document))

    assert result.chunks[0].metadata["page_contributors"] == ()
    assert "page_owner" not in result.chunks[0].metadata


def test_confluence_storage_code_macro_becomes_one_code_chunk_with_page_people() -> None:
    payload = {
        "id": "42",
        "title": "Deployment Guide",
        "space": {"id": "space-1", "key": "ENG"},
        "version": {"number": 3},
        "history": {
            "ownedBy": {"displayName": "Ada Lovelace"},
            "contributors": {"publishers": {"users": [{"displayName": "Grace Hopper"}]}},
        },
        "body": {
            "storage": {
                "value": (
                    "<p>Install the service.</p>"
                    '<ac:structured-macro ac:name="code">'
                    '<ac:parameter ac:name="breakoutMode">wide</ac:parameter>'
                    "<ac:plain-text-body><![CDATA[make install && make check]]>"
                    "</ac:plain-text-body></ac:structured-macro>"
                )
            }
        },
    }
    document = ConfluencePageNormalizer().normalize_payload(
        payload, source_url="https://example.atlassian.net/wiki/spaces/ENG/pages/42"
    )
    profile = make_profile(name="confluence", strategy="confluence", target=80, maximum=100)

    result = make_service(profile).chunk(make_request(document))

    assert [(chunk.chunk_kind, chunk.content) for chunk in result.chunks] == [
        (ChunkKind.TEXT, "Install the service."),
        (ChunkKind.CODE, "make install && make check"),
    ]
    code = result.chunks[1]
    assert code.metadata["page_owner"] == "Ada Lovelace"
    assert code.metadata["page_contributors"] == ("Grace Hopper",)
