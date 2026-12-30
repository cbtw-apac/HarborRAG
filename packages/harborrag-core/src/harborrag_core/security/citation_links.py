"""The one rule for the source link a citation may show a caller.

Every evidence output, from search, chat, by-ID reads and document context, takes its
source link from this module and nowhere else. Only an http or https page survives, without
its fragment, userinfo or path parameters, and with only the query parameters that name the
page. So no presigned signature, session ID, credential, ``s3://`` or ``file://`` link
reaches a caller. The page's host and path stay, an object store's too.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from unicodedata import category
from urllib.parse import SplitResult, urlsplit, urlunsplit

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
_WEB_SCHEMES = frozenset({"https", "http"})
_URI_KEY = "uri"
_ELEMENT_IDS_KEY = "source_element_ids"
_RANGE_KEYS = frozenset(
    {"start_offset", "end_offset", "start_line", "end_line", "page_start", "page_end"}
)
CITATION_LOCATOR_KEYS = frozenset({_URI_KEY, _ELEMENT_IDS_KEY, *_RANGE_KEYS})
"""Every key a citation locator may show a caller: the fields of ``CitationLocator``."""


def safe_citation_uri(value: object) -> str | None:
    """Return the source page ``value`` names, without anything secret, when it is safe.

    A safe page is text of at most ``MAX_RAW_URI_LENGTH`` characters with an http or https
    scheme, a host, a valid port if any, and no userinfo. It holds no character of Unicode
    category C, which covers control, format (such as a bidi override), private-use and
    unassigned characters, and no line or paragraph separator or space other than the ASCII
    space. Its fragment, its path parameters and its query, where a presigned signature
    sits, are dropped, except for the ``PAGE_QUERY_KEYS``. The rest must be at most
    ``MAX_CITATION_URI_LENGTH`` characters.

    Args:
        value: The ``uri`` a citation locator holds, of any type.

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
    ):
        return None
    path = _PATH_PARAMETER.sub("", parsed.path)
    uri = urlunsplit((parsed.scheme, parsed.netloc, path, _page_query(parsed.query), ""))
    return uri if len(uri) <= MAX_CITATION_URI_LENGTH else None


def safe_citation_locator(locator: object) -> dict[str, object]:
    """Return the locator fields a caller may see, with only a safe ``uri``.

    Only ``CITATION_LOCATOR_KEYS`` survive, each only with its own type: an integer range
    bound, a list of text element IDs, or a safe ``uri``. Any other key or value is dropped,
    so no other link or nested mapping can ride along. A locator that is not a mapping gives
    an empty one, and ``locator`` itself is never changed.

    Args:
        locator: A citation locator as a payload or chunk holds it, of any type.

    Returns:
        The surviving entries, in their original order.
    """
    if not isinstance(locator, Mapping):
        return {}
    safe: dict[str, object] = {}
    for key, value in locator.items():
        kept = _safe_locator_value(key, value)
        if kept is not None:
            safe[key] = kept
    return safe


def _is_refused_character(character: str) -> bool:
    """Whether ``character`` is in Unicode category C, or a separator other than the ASCII space."""
    kind = category(character)
    return kind.startswith("C") or (kind.startswith("Z") and character != " ")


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


def _safe_locator_value(key: object, value: object) -> object | None:
    """Return ``value`` when ``key`` is a locator field and ``value`` has its type."""
    if key == _URI_KEY:
        return safe_citation_uri(value)
    if key in _RANGE_KEYS:
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if key == _ELEMENT_IDS_KEY and isinstance(value, list | tuple):
        return value if all(isinstance(item, str) for item in value) else None
    return None
