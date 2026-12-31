"""A citation shows a caller only a plain http or https source page, never a storage link."""

from __future__ import annotations

import pytest

from harborrag_core.chunking import CitationLocator
from harborrag_core.security.citation_links import (
    CITATION_LOCATOR_KEYS,
    object_store_hosts,
    safe_citation_locator,
    safe_citation_uri,
)

pytestmark = [pytest.mark.unit, pytest.mark.acl]

SOURCE_PAGE = "https://docs.example.test/"
SIGNED_URI = "https://rustfs.example.test/artifacts/k?X-Amz-Signature=abc&X-Amz-Credential=c"
UNSIGNED_URI = "https://rustfs.example.test/artifacts/k"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("s3://artifacts/k", None),
        ("file:///srv/x", None),
        (SIGNED_URI, None),
        ("https://storage.example.test/b/k?X-Goog-Signature=abc", None),
        ("https://storage.example.test/b/k?GoogleAccessId=svc&Signature=abc", None),
        ("https://storage.example.test/c/k?sv=2024-01-01&sig=abc", None),
        ("https://storage.example.test/b/k?X%2DAmz%2DSignature=abc", None),
        ("https://storage.googleapis.com/bucket/k", None),
        ("https://account.blob.core.windows.net/c/k", None),
        ("https://b--use1-az4--x-s3.s3express-use1-az4.us-east-1.amazonaws.com/k", None),
        (f"{SOURCE_PAGE}viewer.html?file=https%3A%2F%2Frustfs.example.test%2Fa%2Fk", None),
        (f"{SOURCE_PAGE}viewer.html?file=s3://artifacts/k", None),
        (f"{SOURCE_PAGE}viewer.html?file=%252F%252Frustfs.example.test%252Fk", None),
        (f"{SOURCE_PAGE}viewer?file=+%2F%2Frustfs.example.test%2Fk%3FX-Amz-Signature%3Dabc", None),
        (f"{SOURCE_PAGE}viewer?file=%20%2F%2Frustfs.example.test%2Fk", None),
        (f"{SOURCE_PAGE}viewer?file=%5C%5Crustfs.example.test%5Ck", None),
        (f"{SOURCE_PAGE}viewer?file=https:rustfs.example.test/k", None),
        ("https://s3.amazonaws.com/artifacts/k", None),
        ("https://artifacts.s3.eu-west-1.amazonaws.com/k", None),
        (r"https://artifacts.s3.eu-west-1.amazonaws.com\k", None),
        ("https://u:p@docs.example.test/x", None),
        ("javascript:alert(1)", None),
        ("https://docs.example.test/x\x07y", None),
        ("https://docs.example.test/x\u202ey", None),
        ("https://docs.example.test/x\u2028y", None),
        ("https://docs.example.test/x\u2029y", None),
        ("https://docs.example.test/x\u3000y", None),
        ("https://docs.example.test:99999/x", None),
        ("https://docs.example.test:abc/x", None),
        (f"{SOURCE_PAGE}p?{'q' * 2100}", None),
        (SOURCE_PAGE + "a" * (1025 - len(SOURCE_PAGE)), None),
        (None, None),
    ],
    ids=[
        "object_storage",
        "local_file",
        "signed_url",
        "signed_google_url",
        "signed_google_v2_url",
        "signed_azure_url",
        "signed_url_with_escaped_key",
        "google_storage",
        "azure_storage",
        "amazon_s3_express",
        "page_naming_a_storage_link",
        "page_naming_an_s3_address",
        "page_naming_an_escaped_address",
        "page_naming_an_address_after_a_plus",
        "page_naming_an_address_after_a_space",
        "page_naming_an_address_with_backslashes",
        "page_naming_an_address_without_slashes",
        "amazon_s3",
        "amazon_s3_bucket_host",
        "amazon_s3_bucket_host_before_a_backslash",
        "userinfo",
        "javascript",
        "control_character",
        "format_character",
        "line_separator",
        "paragraph_separator",
        "ideographic_space",
        "port_out_of_range",
        "port_not_numeric",
        "over_2048",
        "1025_characters",
        "not_text",
    ],
)
def test_safe_citation_uri_drops_object_storage_and_signed_urls(
    value: object, expected: str | None
) -> None:
    """Only an http or https page with a host, a valid port and no userinfo survives.

    Mutants killed: a presigned link shown without its signature, which still names the
    internal host, the bucket and the key; the public cloud stores' hosts let through; a
    host compared with the backslash that ends it for a browser; a
    link carried inside a ``file`` parameter, signature included; the
    raw 2048-character bound removed, so an oversized query is only stripped; the
    1024-character bound on the rebuilt URI removed; control characters checked as ``Cc``
    only, which lets a bidi override through; separators and spaces other than the ASCII
    space let through (category ``Z`` unchecked); the port never read, so an out-of-range
    or non-numeric port passes.
    """
    assert safe_citation_uri(value) == expected


@pytest.mark.parametrize(
    "endpoint", ["https://rustfs.example.test:9000", "https://RUSTFS.example.test.:9000"]
)
@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (UNSIGNED_URI, False),
        ("https://RUSTFS.example.test:9000/artifacts/k", False),
        ("https://rustfs.example.test./artifacts/k", False),
        ("https://artifacts.rustfs.example.test/k", False),
        ("https://rustfs%2Eexample.test/artifacts/k", False),
        ("https://rustfs\uff0eexample.test/artifacts/k", False),
        ("https://rustfs\u3002example.test/artifacts/k", False),
        (r"https://rustfs.example.test\artifacts/k", False),
        ("https://rustfs.example.test\uff3cartifacts/k", False),
        ("https://notrustfs.example.test/page", True),
        (f"{SOURCE_PAGE}page", True),
    ],
    ids=[
        "endpoint",
        "other_port",
        "trailing_dot",
        "bucket_host",
        "escaped_dot",
        "full_width_dot",
        "ideographic_dot",
        "backslash_after_the_host",
        "full_width_backslash_after_the_host",
        "other_host",
        "source_page",
    ],
)
def test_a_link_to_the_configured_object_store_is_never_shown(
    endpoint: str, value: str, *, shown: bool
) -> None:
    """An unsigned link names the internal host and key, and an open bucket serves the file.

    Mutants killed: ``storage_hosts`` ignored; the port compared; a bucket's own host let
    through; a host compared as written, when a browser reads it as the store's; and any
    host that only ends in the same text refused.
    """
    hosts = object_store_hosts(endpoint)

    assert safe_citation_uri(value, storage_hosts=hosts) == (value if shown else None)
    assert safe_citation_locator({"uri": value}, storage_hosts=hosts) == (
        {"uri": value} if shown else {}
    )


@pytest.mark.parametrize(
    "endpoint", ["https://rustfs.b\u00fccher.test", "https://rustfs.xn--bcher-kva.test"]
)
@pytest.mark.parametrize("host", ["rustfs.b\u00fccher.test", "rustfs.xn--bcher-kva.test"])
def test_an_object_store_host_is_refused_in_either_of_its_spellings(
    endpoint: str, host: str
) -> None:
    """Mutant killed: the hosts compared as written, when a browser reads both as one."""
    hosts = object_store_hosts(endpoint)

    assert safe_citation_uri(f"https://{host}/artifacts/k", storage_hosts=hosts) is None
    assert safe_citation_uri("https://wiki.b\u00fccher.test/page", storage_hosts=hosts) is not None


def test_a_deployment_without_an_endpoint_has_no_object_store_host() -> None:
    """Mutant killed: an empty host in the set, which every link's host would end with."""
    assert object_store_hosts(None) == frozenset()
    assert object_store_hosts("") == frozenset()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            f"{SOURCE_PAGE}Doc.aspx?sourcedoc=%7BA-1%7D&file=Plan.docx&action=edit&sig=abc#p2",
            f"{SOURCE_PAGE}Doc.aspx?sourcedoc=%7BA-1%7D&file=Plan.docx",
        ),
        (
            f"{SOURCE_PAGE}viewpage.action?pageId=42&token=abc",
            f"{SOURCE_PAGE}viewpage.action?pageId=42",
        ),
        (
            f"{SOURCE_PAGE}Doc.aspx?file=Q3%20plan%20%28100%25%29%2C%20v2.docx",
            f"{SOURCE_PAGE}Doc.aspx?file=Q3%20plan%20%28100%25%29%2C%20v2.docx",
        ),
        (f"{SOURCE_PAGE}page;jsessionid=ABC123?x=1", f"{SOURCE_PAGE}page"),
        (f"{SOURCE_PAGE}a;b/page", f"{SOURCE_PAGE}a;b/page"),
    ],
    ids=[
        "sharepoint_office_file",
        "confluence_page",
        "file_name_with_marks",
        "session_in_path",
        "plain_semicolon",
    ],
)
def test_safe_citation_uri_keeps_what_names_the_page_and_nothing_else(
    value: str, expected: str
) -> None:
    """The link still opens its own page, and carries no signature, token or session.

    Mutants killed: the whole query dropped, so each Office file of a SharePoint site is
    cited by one link that opens none of them; the whole query kept; and the session ID of a
    ``;jsessionid=`` path kept.
    """
    assert safe_citation_uri(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://confluence.example.test/display/DOC/Page",
        SOURCE_PAGE + "a" * (1024 - len(SOURCE_PAGE)),
    ],
    ids=["source_page", "1024_characters"],
)
def test_safe_citation_uri_keeps_a_plain_source_page(value: str) -> None:
    """A plain source page, up to 1024 characters, comes back unchanged.

    Mutant killed: ``<`` for ``<=`` on the 1024-character limit.
    """
    assert safe_citation_uri(value) == value


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        (
            {"uri": "s3://artifacts/k", "page_start": 2, "page_end": 3},
            {"page_start": 2, "page_end": 3},
        ),
        (
            {"uri": SIGNED_URI, "start_line": 4, "end_line": 9, "source_element_ids": ["p1"]},
            {"start_line": 4, "end_line": 9, "source_element_ids": ["p1"]},
        ),
        ({"start_offset": 0, "end_offset": 12}, {"start_offset": 0, "end_offset": 12}),
        ("https://docs.example.test/x", {}),
        (None, {}),
    ],
    ids=["object_storage_uri", "signed_uri", "no_uri", "not_a_mapping", "missing"],
)
def test_safe_citation_locator_keeps_ranges_and_drops_an_unsafe_uri(
    locator: object, expected: dict[str, object]
) -> None:
    """The locator keeps its ranges and element IDs, and its ``uri`` only when it is safe.

    Mutant killed: an unsafe ``uri`` left in the locator.
    """
    before = repr(locator)

    assert safe_citation_locator(locator) == expected
    assert repr(locator) == before


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        (
            {
                "url": SIGNED_URI,
                "href": SIGNED_URI,
                "links": {"uri": SIGNED_URI},
                "page_start": 2,
                "page_end": 3,
            },
            {"page_start": 2, "page_end": 3},
        ),
        (
            {
                "page_start": {"uri": SIGNED_URI},
                "page_end": [SIGNED_URI],
                "start_line": True,
                "end_line": "9",
                "source_element_ids": [{"href": SIGNED_URI}],
                "start_offset": 0,
                "end_offset": 12,
            },
            {"start_offset": 0, "end_offset": 12},
        ),
    ],
    ids=["unknown_keys", "ill_typed_values"],
)
def test_safe_citation_locator_drops_unknown_keys_and_ill_typed_values(
    locator: dict[str, object], expected: dict[str, object]
) -> None:
    """Only locator fields holding their own type survive, so no other link can ride along.

    Mutants killed: an unknown locator key passes through, such as ``url``, ``href`` or a
    nested mapping; a known key keeps a value of the wrong type, such as a nested mapping
    under ``page_start``.
    """
    assert safe_citation_locator(locator) == expected


def test_the_locator_allow_list_names_every_citation_locator_field() -> None:
    """The allow-list is exactly the fields of ``CitationLocator``.

    A field added to the model must be judged for links before it can reach a caller.

    Mutant killed: the allow-list drifts from the model, so a real field is dropped or a
    field the model no longer has is kept.
    """
    assert frozenset(CitationLocator.model_fields) == CITATION_LOCATOR_KEYS
