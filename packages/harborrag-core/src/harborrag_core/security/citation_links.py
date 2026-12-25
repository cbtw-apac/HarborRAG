"""The one rule for the source link a citation may show a caller.

Every evidence output, from search, chat, by-ID reads and document context, takes its
source link from this module and nowhere else. Only an http or https page survives, without
its fragment, userinfo or path parameters, and with only the query parameters that name the
page. So no presigned signature, session ID, credential, ``s3://`` or ``file://`` link
reaches a caller. A link to an object store is refused whole, because its host and key are
internal, and a reachable bucket would serve the file past the access check.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from unicodedata import category, normalize
from urllib.parse import SplitResult, unquote, urlsplit, urlunsplit

MAX_RAW_URI_LENGTH = 2048
"""The longest stored URI considered at all, query included."""
MAX_CITATION_URI_LENGTH = 1024
"""The longest URI a citation shows, once everything a caller may not see is dropped."""
PAGE_QUERY_KEYS = frozenset({"sourcedoc", "file", "pageid"})
"""Query parameters, in lower case, that say which page a link opens.

SharePoint opens every Office file at one ``Doc.aspx`` and names the file in ``sourcedoc``
and ``file``; Confluence names a page in ``pageId``. Without them the link opens another page.
"""
_PATH_PARAMETER = re.compile(r";[^/;=]+=[^/;]*")
"""A ``;name=value`` in a path, where ``;jsessionid=...`` carries a session."""
_SIGNED_STORAGE_KEYS = ("x-amz-", "x-goog-", "awsaccesskeyid", "googleaccessid")
"""How the query parameters of a presigned object-store link start, in lower case."""
_AZURE_SIGNATURE_KEYS = frozenset({"sig", "sv"})
"""The query parameters that together mark an Azure shared access signature."""
_CLOUD_STORAGE_HOST = re.compile(
    r"(?:^|\.)(?:"
    r"s3(?:express)?[.-](?:[a-z0-9-]+\.)*amazonaws\.com(?:\.cn)?"
    r"|storage\.googleapis\.com|storage\.cloud\.google\.com"
    r"|(?:blob|dfs)\.core\.windows\.net"
    r")$"
)
"""The hosts of Amazon S3, Google Cloud Storage and Azure Blob Storage, buckets included."""
_WEB_SCHEMES = frozenset({"https", "http"})
_URI_KEY = "uri"
_ELEMENT_IDS_KEY = "source_element_ids"
_RANGE_KEYS = frozenset(
    {"start_offset", "end_offset", "start_line", "end_line", "page_start", "page_end"}
)
CITATION_LOCATOR_KEYS = frozenset({_URI_KEY, _ELEMENT_IDS_KEY, *_RANGE_KEYS})
"""Every key a citation locator may show a caller: the fields of ``CitationLocator``."""


def object_store_hosts(endpoint_url: str | None) -> frozenset[str]:
    """Return the hosts whose links no citation may show, for a configured object store.

    Args:
        endpoint_url: The object store's endpoint, or ``None`` when it has none, as for
            Amazon S3. The hosts of the public cloud stores are always refused.

    Returns:
        The endpoint's host in lower case, without its port, or nothing.
    """
    parsed = _split(endpoint_url) if endpoint_url else None
    host = _comparable_host(parsed) if parsed is not None else ""
    return frozenset({host}) if host else frozenset()


def safe_citation_uri(value: object, *, storage_hosts: frozenset[str] = frozenset()) -> str | None:
    """Return the source page ``value`` names, without anything secret, when it is safe.

    A safe page is text of at most ``MAX_RAW_URI_LENGTH`` characters with an http or https
    scheme, a host, a valid port if any, and no userinfo. It holds no character of Unicode
    category C, which covers control, format (such as a bidi override), private-use and
    unassigned characters, and no line or paragraph separator or space other than the ASCII
    space. Its fragment, its path parameters and its query, where a presigned signature
    sits, are dropped, except for the ``PAGE_QUERY_KEYS``. The rest must be at most
    ``MAX_CITATION_URI_LENGTH`` characters. A presigned object-store link, a link to a
    public cloud store or to one of ``storage_hosts``, and a page that takes another
    address as its file are not safe pages.

    Args:
        value: The ``uri`` a citation locator holds, of any type.
        storage_hosts: ``object_store_hosts`` of the deployment.

    Returns:
        The page's link, or ``None`` when ``value`` is not a safe page.
    """
    if (
        not isinstance(value, str)
        or len(value) > MAX_RAW_URI_LENGTH
        or any(map(_is_refused_character, value))
    ):
        return None
    parsed = _split(value)
    if (
        parsed is None
        or parsed.scheme not in _WEB_SCHEMES
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or _is_object_store_link(parsed, storage_hosts)
    ):
        return None
    path = _PATH_PARAMETER.sub("", parsed.path)
    query = _page_query(parsed.query)
    if _names_another_address(query):
        return None
    uri = urlunsplit((parsed.scheme, parsed.netloc, path, query, ""))
    return uri if len(uri) <= MAX_CITATION_URI_LENGTH else None


def safe_citation_locator(
    locator: object, *, storage_hosts: frozenset[str] = frozenset()
) -> dict[str, object]:
    """Return the locator fields a caller may see, with only a safe ``uri``.

    Only ``CITATION_LOCATOR_KEYS`` survive, each only with its own type: an integer range
    bound, a list of text element IDs, or a safe ``uri``. Any other key or value is dropped,
    so no other link or nested mapping can ride along. A locator that is not a mapping gives
    an empty one, and ``locator`` itself is never changed.

    Args:
        locator: A citation locator as a payload or chunk holds it, of any type.
        storage_hosts: ``object_store_hosts`` of the deployment.

    Returns:
        The surviving entries, in their original order.
    """
    if not isinstance(locator, Mapping):
        return {}
    safe: dict[str, object] = {}
    for key, value in locator.items():
        kept = _safe_locator_value(key, value, storage_hosts)
        if kept is not None:
            safe[key] = kept
    return safe


def _is_refused_character(character: str) -> bool:
    """Whether ``character`` is in Unicode category C, or a separator other than the ASCII space."""
    kind = category(character)
    return kind.startswith("C") or (kind.startswith("Z") and character != " ")


def _is_object_store_link(parsed: SplitResult, storage_hosts: frozenset[str]) -> bool:
    """Whether a link is presigned, or its host is an object store's or a bucket's under it.

    A host with a percent escape or a backslash is refused too, because a browser reads
    another host there: it decodes the escape, and it ends the host at the backslash.
    """
    host = _comparable_host(parsed)
    keys = {unquote(parameter.partition("=")[0]).lower() for parameter in parsed.query.split("&")}
    return (
        any(mark in host for mark in ("%", "\\"))
        or any(key.startswith(_SIGNED_STORAGE_KEYS) for key in keys)
        or keys >= _AZURE_SIGNATURE_KEYS
        or _CLOUD_STORAGE_HOST.search(host) is not None
        or any(host == store or host.endswith(f".{store}") for store in storage_hosts)
    )


def _comparable_host(parsed: SplitResult) -> str:
    """Return the host as a browser resolves it: ASCII, lower case, plain dots, none at the end.

    A name in another script and its ``xn--`` form are one host, so both become the latter.
    """
    host = normalize("NFKC", parsed.hostname or "").lower().replace("\u3002", ".").rstrip(".")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _names_another_address(query: str) -> bool:
    """Whether a kept parameter's value may be a link, which would carry past every check.

    A file name or page ID holds no ``:``, ``?``, backslash or ``//``, and every form of a
    link that a browser follows to another host holds one of them.
    """
    values = [parameter.partition("=")[2] for parameter in query.split("&")]
    decoded = [unquote(unquote(unquote(value))) for value in values]
    return any(mark in value for value in decoded for mark in (":", "?", "\\", "//"))


def _page_query(query: str) -> str:
    """Return ``query`` with only the parameters that name the page, as they were written."""
    return "&".join(
        parameter
        for parameter in query.split("&")
        if parameter.partition("=")[0].lower() in PAGE_QUERY_KEYS
    )


def _split(value: str) -> SplitResult | None:
    """Split ``value``, or return ``None`` when its host or port cannot be parsed.

    Reading ``port`` is what checks it: an out-of-range or non-numeric port raises.
    """
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    return parsed


def _safe_locator_value(key: object, value: object, storage_hosts: frozenset[str]) -> object | None:
    """Return ``value`` when ``key`` is a locator field and ``value`` has its type."""
    if key == _URI_KEY:
        return safe_citation_uri(value, storage_hosts=storage_hosts)
    if key in _RANGE_KEYS:
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if key == _ELEMENT_IDS_KEY and isinstance(value, list | tuple):
        return value if all(isinstance(item, str) for item in value) else None
    return None
