from __future__ import annotations

from dataclasses import dataclass, field, replace
from html.parser import HTMLParser

from .errors import ConfluenceNormalizationError
from .macros import normalize_macro_key
from .nodes import ConfluenceNode

_TAG_KINDS = {
    "p": "paragraph",
    "ul": "list",
    "ol": "list",
    "li": "list_item",
    "pre": "code_block",
    "blockquote": "quote",
    "table": "table",
    "tr": "table_row",
    "td": "table_cell",
    "th": "table_header",
    "caption": "caption",
    "a": "link",
    "img": "media",
    "ri:attachment": "media",
    "ri:page": "link",
    "ac:structured-macro": "macro",
    "ac:rich-text-body": "group",
    "ac:plain-text-body": "macro_source",
}
_VOID_TAGS = frozenset({"br", "hr", "img", "meta", "link", "input", "ri:attachment", "ri:page"})
_CODE_MACROS = frozenset({"code", "noformat"})
_CDATA_PREFIX = "CDATA["


class StorageTextParser(HTMLParser):
    """HTML parser that reads the CDATA sections of storage format as text.

    Confluence keeps the text of code blocks and of some links in CDATA, which
    ``HTMLParser`` drops by default.
    """

    def unknown_decl(self, data: str) -> None:
        """Pass the content of a CDATA section to ``handle_data``."""
        if data.startswith(_CDATA_PREFIX):
            self.handle_data(data.removeprefix(_CDATA_PREFIX))


@dataclass(slots=True)
class _MutableNode:
    tag: str
    attributes: dict[str, str]
    path: tuple[int, ...]
    text: list[str] = field(default_factory=list)
    children: list[_MutableNode] = field(default_factory=list)


def is_code_macro(name: str) -> bool:
    """Report whether a macro's plain-text body is code to index, not markup or source."""
    return normalize_macro_key(name) in _CODE_MACROS


class _TreeParser(StorageTextParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _MutableNode("document", {}, (0,))
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self._stack[-1]
        node = _MutableNode(
            tag.lower(),
            {key.lower(): value or "" for key, value in attrs},
            (*parent.path, len(parent.children)),
        )
        parent.children.append(node)
        if tag.lower() not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == normalized:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].text.append(data)


class ConfluenceMarkupParser:
    """Parse storage-format XML or rendered HTML with one tolerant tree policy."""

    def parse(self, value: str) -> ConfluenceNode:
        parser = _TreeParser()
        try:
            parser.feed(value)
            parser.close()
        except (AssertionError, ValueError) as exc:
            raise ConfluenceNormalizationError("Confluence markup body is malformed") from exc
        if not parser.root.children and not "".join(parser.root.text).strip():
            raise ConfluenceNormalizationError("Confluence markup body is empty")
        return self._node(parser.root)

    def _node(self, value: _MutableNode) -> ConfluenceNode:
        tag = value.tag
        attributes: dict[str, object] = dict(value.attributes)
        source_id = (
            value.attributes.get("data-local-id")
            or value.attributes.get("data-node-id")
            or value.attributes.get("id")
            or value.attributes.get("ac:macro-id")
            or f"markup:{'.'.join(str(part) for part in value.path)}"
        )
        code = self._code_text(value)
        if code is not None:
            return ConfluenceNode(kind="code_block", source_id=source_id, text=code)
        children = tuple(self._node(child) for child in value.children)
        link_text = self._child_text(value, "ac:plain-text-link-body")
        if tag == "ac:link" and link_text:
            return self._text_link(source_id, link_text, children)
        kind = self._kind(value)
        if tag.startswith("h") and len(tag) == 2 and tag[1].isdigit():
            attributes["level"] = int(tag[1])
        if tag in {"ul", "ol"}:
            attributes["ordered"] = tag == "ol"
        if tag == "ac:structured-macro":
            macro_name = value.attributes.get("ac:name", "unknown")
            attributes["macro_name"] = macro_name
            attributes["parameters"] = self._macro_parameters(value)
            if self._is_include_macro(macro_name):
                attributes.update(self._include_target(value))
            children = tuple(
                child for child in children if child.kind not in {"macro_parameter", "macro_source"}
            )
        if tag == "ri:attachment":
            attributes["filename"] = value.attributes.get("ri:filename", "")
            attributes["attachment_id"] = value.attributes.get("ri:content-id", "")
        if tag == "ri:page":
            attributes["target_page_id"] = value.attributes.get("ri:content-id", "")
            attributes["target_title"] = value.attributes.get("ri:content-title", "")
        return ConfluenceNode(
            kind=kind,
            source_id=source_id,
            text="".join(value.text),
            attributes=attributes,
            children=children,
        )

    @staticmethod
    def _kind(value: _MutableNode) -> str:
        tag = value.tag
        if tag.startswith("h") and len(tag) == 2 and tag[1] in "123456":
            return "heading"
        if tag == "ac:parameter":
            return "macro_parameter"
        if tag == "details":
            return "expand"
        classes = set(value.attributes.get("class", "").lower().split())
        if "confluence-information-macro" in classes or "panel" in classes:
            return "panel"
        return _TAG_KINDS.get(tag, "group")

    @classmethod
    def _code_text(cls, value: _MutableNode) -> str | None:
        """Return the text of a code macro, or ``None`` for any other element."""
        if value.tag != "ac:structured-macro" or not is_code_macro(
            value.attributes.get("ac:name", "")
        ):
            return None
        return cls._child_text(value, "ac:plain-text-body")

    @staticmethod
    def _child_text(value: _MutableNode, tag: str) -> str | None:
        """Return the text of the first direct child with this tag, or ``None`` without one."""
        child = next((child for child in value.children if child.tag == tag), None)
        return None if child is None else "".join(child.text)

    @staticmethod
    def _text_link(
        source_id: str, text: str, children: tuple[ConfluenceNode, ...]
    ) -> ConfluenceNode:
        """Put a link's custom text on its target, so that it is one inline reference."""
        target = next((child for child in children if child.kind in {"link", "media"}), None)
        if target is None:
            return ConfluenceNode(kind="link", source_id=source_id, text=text)
        return replace(target, text=text)

    @staticmethod
    def _macro_parameters(value: _MutableNode) -> dict[str, str]:
        parameters: dict[str, str] = {}
        for child in value.children:
            if child.tag != "ac:parameter":
                continue
            name = child.attributes.get("ac:name", "")
            parameter_value = "".join(child.text).strip()
            if name and parameter_value:
                parameters[name] = parameter_value
        return parameters

    @staticmethod
    def _is_include_macro(value: str) -> bool:
        return value.strip().casefold().replace("_", "-") in {
            "include",
            "excerpt-include",
        }

    @classmethod
    def _include_target(cls, value: _MutableNode) -> dict[str, str]:
        page = cls._first_descendant(value, "ri:page")
        if page is None:
            return {}
        return {
            "include_target_page_id": page.attributes.get("ri:content-id", "").strip(),
            "include_target_title": page.attributes.get("ri:content-title", "").strip(),
            "include_target_space_key": page.attributes.get("ri:space-key", "").strip(),
        }

    @classmethod
    def _first_descendant(
        cls,
        value: _MutableNode,
        tag: str,
    ) -> _MutableNode | None:
        for child in value.children:
            if child.tag == tag:
                return child
            descendant = cls._first_descendant(child, tag)
            if descendant is not None:
                return descendant
        return None
