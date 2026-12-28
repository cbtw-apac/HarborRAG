from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from harborrag_core.domain import DocumentBlockKind

_SENSITIVE_PARAMETER = re.compile(
    r"(?:authorization|credential|password|secret|session|signature|signed|token)",
    re.IGNORECASE,
)
_QUERY = r"(?:(?![\s,;|](?:[a-z][a-z0-9+.-]*:)?//)[^\x20\xa0])*(?<![\s)\]>])"
_URL = re.compile(
    rf"""
    (?P<start> (?: : | (?:^|[^\w/:]) (?=//[^\x20\xa0/?#]+(?:[/.@]|[?#][^\s=/]+=)) ) // )
    (?: [^\x20\xa0/?#:]*:[^\x20\xa0/?#]*@ | [^\s/?#:,|<>()]*@ )?
    (?P<address> (?: (?!://|[\s,;|]//)[^\x20\xa0?#] )* )
    (?: [?#]{_QUERY} (?: (?:(?!//).)* &[\w.%-]+={_QUERY} )? )?
    """,
    re.VERBOSE | re.IGNORECASE | re.DOTALL,
)
"""One URL inside free text: its start, userinfo, address, then query and fragment.

- A URL without a scheme counts only when a host follows, so a title such as
  ``//Team #1`` is not one.
- A lone user name holds no separator, so ``https://host,alex@example.com`` keeps its host.
- A space ends a URL, and a tab or line break does not, because URL parsers ignore those.
- A separator followed by another URL ends this one, so each URL of a list is cleaned.
- A query goes on after a space when ``&name=`` follows, as in ``?name=My File&token=...``.
- Closing brackets after a query belong to the text around the URL.
"""
_ALLOWED_PARAMETER_NAMES = frozenset(
    {
        "title",
        "name",
        "id",
        "local-id",
        "active",
        "layout",
        "icon",
        "type",
        "tab",
        "label",
        "labels",
    }
)


@dataclass(frozen=True, slots=True)
class MacroHandling:
    kind: DocumentBlockKind
    title: str | None
    parameters: Mapping[str, str]
    warning: str | None = None


class ConfluenceMacroHandler(Protocol):
    keys: frozenset[str]
    emits_container: bool
    emits_visible_content: bool
    emits_table: bool
    needs_rendered_fallback: bool

    def handle(self, macro_key: str, parameters: Mapping[str, object]) -> MacroHandling:
        """Describe one known macro without flattening its children."""


class _ContainerMacroHandler:
    def __init__(
        self,
        keys: frozenset[str],
        kind: DocumentBlockKind,
        *,
        default_title: str | None = None,
        emits_table: bool = False,
    ) -> None:
        self.keys = keys
        self.kind = kind
        self.default_title = default_title
        self.emits_container = True
        self.emits_visible_content = True
        self.emits_table = emits_table
        self.needs_rendered_fallback = False

    def handle(self, macro_key: str, parameters: Mapping[str, object]) -> MacroHandling:
        del macro_key
        safe = filter_macro_parameters(parameters)
        title = safe.get("title") or safe.get("name") or self.default_title
        return MacroHandling(self.kind, title, safe)


class _IncludeMacroHandler:
    keys = frozenset({"include", "excerpt-include"})
    emits_container = False
    emits_visible_content = False
    emits_table = False
    needs_rendered_fallback = True

    def handle(self, macro_key: str, parameters: Mapping[str, object]) -> MacroHandling:
        del macro_key
        safe = filter_macro_parameters(parameters)
        return MacroHandling(
            DocumentBlockKind.LINK_REFERENCE,
            safe.get("title") or safe.get("name"),
            safe,
        )


class GenericMacroHandler:
    keys: frozenset[str] = frozenset()
    emits_container = True
    emits_visible_content = True
    emits_table = False
    needs_rendered_fallback = True

    def handle(self, macro_key: str, parameters: Mapping[str, object]) -> MacroHandling:
        safe = filter_macro_parameters(parameters)
        title = safe.get("title") or safe.get("name")
        return MacroHandling(
            DocumentBlockKind.UNSUPPORTED,
            title,
            safe,
            warning=f"unsupported Confluence macro preserved: {macro_key}",
        )


class ConfluenceMacroHandlerRegistry:
    """Resolve explicit native and commonly deployed macro aliases."""

    def __init__(self, handlers: tuple[ConfluenceMacroHandler, ...] | None = None) -> None:
        selected = handlers or default_macro_handlers()
        self._handlers: dict[str, ConfluenceMacroHandler] = {}
        for handler in selected:
            for key in handler.keys:
                normalized = normalize_macro_key(key)
                if normalized in self._handlers:
                    raise ValueError(f"duplicate Confluence macro handler: {normalized}")
                self._handlers[normalized] = handler
        self._generic = GenericMacroHandler()

    def resolve(self, macro_key: str) -> ConfluenceMacroHandler:
        return self._handlers.get(normalize_macro_key(macro_key), self._generic)


def default_macro_handlers() -> tuple[ConfluenceMacroHandler, ...]:
    return (
        _IncludeMacroHandler(),
        _ContainerMacroHandler(
            frozenset({"expand", "details"}),
            DocumentBlockKind.EXPAND,
            default_title="Details",
        ),
        _ContainerMacroHandler(
            frozenset({"panel", "info", "note", "tip", "warning"}),
            DocumentBlockKind.PANEL,
        ),
        _ContainerMacroHandler(
            frozenset(
                {
                    "tabs",
                    "tab-set",
                    "tabset",
                    "navitabs",
                    "aui-tabs",
                    "localtabgroup",
                }
            ),
            DocumentBlockKind.TAB_SET,
        ),
        _ContainerMacroHandler(
            frozenset({"tab", "navitab", "aui-tab", "localtab"}),
            DocumentBlockKind.TAB,
        ),
        _ContainerMacroHandler(
            frozenset({"page-properties", "details-summary"}),
            DocumentBlockKind.MACRO,
            emits_table=True,
        ),
    )


def normalize_macro_key(value: str) -> str:
    return value.strip().lower().replace("_", "-").replace(" ", "-")


def filter_macro_parameters(parameters: Mapping[str, object]) -> Mapping[str, str]:
    """Keep useful display parameters while removing credentials and signed URLs."""

    safe: dict[str, str] = {}
    for raw_key, raw_value in parameters.items():
        key = str(raw_key).strip().lower()
        if key not in _ALLOWED_PARAMETER_NAMES or _SENSITIVE_PARAMETER.search(key):
            continue
        value = str(raw_value).strip()
        if not value:
            continue
        safe[key] = strip_url_secrets(value)[:512]
    return safe


def strip_url_secrets(text: str) -> str:
    """Remove the userinfo, query and fragment of every URL in a title or parameter.

    The text is not parsed as a URL, because ``urlsplit`` raises on a title such as
    ``https://[Draft]/notes``.

    Args:
        text: Free text that may be, or hold, a URL.

    Returns:
        The text with each URL reduced to its scheme, host and path.
    """
    return _URL.sub(r"\g<start>\g<address>", text)
