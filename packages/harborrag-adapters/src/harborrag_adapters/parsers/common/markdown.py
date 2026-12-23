"""The Markdown step: Markdown in, typed document elements out.

Every reader that answers in Markdown goes through this one step, so headings,
tables, lists and code reach the chunker the same way whatever read the file.
It drops inline markup and keeps every word.

Typical usage example:

    elements = markdown_elements("# Setup\\n\\nInstall it.", source_id="guide")
    text = elements_text(elements)
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import compress

from harborrag_adapters._shared.text.html_markdown import html_to_markdown
from harborrag_adapters._shared.text.languages import guess_language
from harborrag_adapters._shared.text.markdown_tables import escape_table_cell
from harborrag_core.domain.element import DocumentElement, ElementType

_FENCE = re.compile(r"^(`{3,}(?=[^`]*$)|~{3,})")
"""A fence opener. A backtick fence's info string holds no backtick (CommonMark)."""
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_CLOSING_HASHES = re.compile(r"\s+#+$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+\S")
_LIST_START = re.compile(r"^\s{0,3}(?:[-*+]|1[.)])\s+\S")
"""A list item that may follow a paragraph without a blank line, unlike ``2019. ``."""
_RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_QUOTE = re.compile(r"^\s{0,3}>\s?")
_FOOTNOTE = re.compile(r"^\s{0,3}\[\^([^\]\s]+)\]:\s*")
_SEPARATOR_CELL = re.compile(r":?-{3,}:?")
_TABLE_OPEN = re.compile(r"<table\b", re.IGNORECASE)
_TABLE_CLOSE = re.compile(r"</table\s*>", re.IGNORECASE)
_LINE_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TEXT_MARKUP = re.compile(
    r"<[^<>]*>|\$\$[^$<]+\$\$|\$(?=\S)[^$\n<]+(?<=\S)\$(?!\w)|(?P<literal>[\\`*_~\[])"
)
"""Tags, formulas, and characters that are plain text in HTML but markup in Markdown."""

_KEPT_AS_WRITTEN = re.compile(
    r"(?P<ticks>(?<!`)`+(?!`))(?P<code>.+?)(?<!`)(?P=ticks)(?!`)"
    r"|(?P<math>\$\$.+?\$\$|(?<![\w$\\])\$(?=\S)[^$\n]+?(?<=\S)\$(?![\w$]))"
    r"|(?P<name>(?<!\w)__\w+__(?!\w))"
    r"|\\(?P<escaped>[!-/:-@\[-`{-~])",
    re.DOTALL,
)
"""Code, formulas, names such as ``__init__`` and escaped characters. None holds markup."""
_LINK = re.compile(
    r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]"
    r"\((?:<[^<>\n]*>|(?:[^()\s]|\([^()\s]*\))*)(?:\s+\"[^\"\n]*\")?\)"
)
_FOOTNOTE_MARK = re.compile(r"\[\^([^\]\s]+)\]")
_MARKERS = re.compile(r"\*+|_+|~{2}")
"""Runs that may open or close bold, italic or struck text."""
_HELD = re.compile("\ue000(\\d+)\ue001")
_HELD_MARKS = str.maketrans("", "", "\ue000\ue001")


@dataclass(frozen=True, slots=True)
class MarkdownBlock:
    """One block of a Markdown document, without its markup.

    Attributes:
        kind: Type of the element the block becomes.
        content: Text of the block. A table holds one row per line, cells split by tabs.
        first_line: Line the block starts on, from 1.
        last_line: Line the block ends on.
        metadata: Heading level, code language or table size.
    """

    kind: ElementType
    content: str
    first_line: int
    last_line: int
    metadata: dict[str, object] = field(default_factory=dict)


def markdown_blocks(markdown: str) -> Iterator[MarkdownBlock]:
    """Split Markdown into headings, paragraphs, lists, tables, code and footnotes.

    Args:
        markdown: CommonMark with pipe tables. A table may also be an HTML ``<table>``.

    Yields:
        The blocks in reading order. An empty table is left out.
    """
    return _BlockReader(markdown.splitlines()).blocks()


def markdown_elements(
    markdown: str,
    *,
    source_id: str,
    metadata: Mapping[str, object] | None = None,
) -> list[DocumentElement]:
    """Turn Markdown a reader produced into document elements.

    Args:
        markdown: The reader's Markdown.
        source_id: Prefix of every element ID, unique within the document.
        metadata: Facts to store on every element, such as its page.

    Returns:
        The elements in reading order.
    """
    return [
        DocumentElement(
            id=f"{source_id}:{index}",
            type=block.kind,
            content=block.content,
            metadata={**block.metadata, **(metadata or {})},
        )
        for index, block in enumerate(markdown_blocks(markdown))
    ]


def elements_text(elements: Iterable[DocumentElement]) -> str:
    """Join elements into one text that still shows headings and tables."""
    return "\n\n".join(filter(None, map(_element_text, elements)))


def _element_text(element: DocumentElement) -> str:
    content = element.content or ""
    level = element.metadata.get("level")
    if element.type == "heading" and isinstance(level, int):
        return f"{'#' * level} {content}"
    if element.type == "table":
        return _pipe_table_text(content, has_header=element.metadata.get("header_rows") != 0)
    return content


def _pipe_table_text(content: str, *, has_header: bool) -> str:
    """Write a table element as a pipe table, whose header is empty when it has none."""
    rows = [line.split("\t") for line in content.splitlines()]
    if not has_header:
        rows.insert(0, [""] * len(rows[0]))
    rows.insert(1, ["---"] * len(rows[0]))
    return "\n".join(f"| {' | '.join(map(escape_table_cell, row))} |" for row in rows)


def plain_text(markdown: str) -> str:
    """Drop the inline markup of one block and keep its words.

    Emphasis, link targets and escapes go. Code, formulas and names such as
    ``max_input_bytes`` stay exactly as written.
    """
    held: list[str] = []

    def hold(match: re.Match[str]) -> str:
        held.append(match["code"] or match["math"] or match["name"] or match["escaped"])
        return f"\ue000{len(held) - 1}\ue001"

    text = _KEPT_AS_WRITTEN.sub(hold, markdown.translate(_HELD_MARKS))
    text = _LINE_BREAK.sub("\n", text)
    text = _FOOTNOTE_MARK.sub(r"[\1]", _LINK.sub(r"\1", text))
    text = html.unescape(_without_emphasis(text))
    text = _HELD.sub(lambda match: held[int(match[1])], text)
    return "\n".join(line.rstrip() for line in text.splitlines()).strip("\n")


def _without_emphasis(text: str) -> str:
    """Drop the markers of bold, italic and struck text, in one pass over the text.

    A marker that nothing closes, as in ``2 * 3`` or ``Zhang*``, is text and stays.
    """
    keep = bytearray(b"\x01") * len(text)
    open_runs: dict[str, list[tuple[int, int]]] = {"*": [], "_": [], "~": []}
    for run in _MARKERS.finditer(text):
        start, end = run.span()
        openers = open_runs[text[start]]
        if _may_close(text, start, end):
            while start < end and openers:
                opener_start, opener_end = openers.pop()
                width = min(end - start, opener_end - opener_start)
                keep[start : start + width] = bytes(width)
                keep[opener_end - width : opener_end] = bytes(width)
                start += width
                if opener_start < opener_end - width:
                    openers.append((opener_start, opener_end - width))
        if start < end and _may_open(text, start, end):
            openers.append((start, end))
    return "".join(compress(text, keep))


def _may_open(text: str, start: int, end: int) -> bool:
    """Tell whether the run may open emphasis: text follows, and it is not inside a word."""
    before, after = text[start - 1 : start], text[end : end + 1]
    if not after or after.isspace():
        return False
    if text[start] == "_":
        return not before.isalnum()
    return end - start > 1 or after.isalnum() or not before.isalnum()


def _may_close(text: str, start: int, end: int) -> bool:
    """Tell whether the run may close emphasis, the mirror image of opening it."""
    before, after = text[start - 1 : start], text[end : end + 1]
    if not before or before.isspace():
        return False
    if text[start] == "_":
        return not after.isalnum()
    return end - start > 1 or before.isalnum() or not after.isalnum()


def _one_line(markdown: str) -> str:
    return " ".join(plain_text(markdown).split())


class _BlockReader:
    """Walks the lines of one document from top to bottom.

    Args:
        lines: The document, without line ends.
    """

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._index = 0
        self._open_table = False

    def blocks(self) -> Iterator[MarkdownBlock]:
        """Yield every block that has content."""
        while self._index < len(self._lines):
            start = self._index
            kind, content, metadata = (
                self._code() or self._html_table() or self._pipe_table() or self._text()
            )
            if content:
                yield MarkdownBlock(kind, content, start + 1, self._index, metadata)

    def _code(self) -> _Found | None:
        """Read a fenced block, which an unclosed fence extends to the end."""
        line = self._lines[self._index]
        opener = _FENCE.match(line.strip())
        if opener is None:
            return None
        fence, indent = opener[1], _indent(line)
        language = guess_language(fence_info=line.strip()[len(fence) :])
        body: list[str] = []
        self._index += 1
        while self._index < len(self._lines):
            line = self._lines[self._index]
            self._index += 1
            if _closes_fence(line, fence, indent):
                break
            body.append(line)
        return "code", "\n".join(body).strip(), {"code_language": language} if language else {}

    def _html_table(self) -> _Found | None:
        """Read an HTML table that starts its own line. An unclosed one is text."""
        if self._open_table or not _TABLE_OPEN.match(self._lines[self._index].lstrip()):
            return None
        depth = 0
        for end in range(self._index, len(self._lines)):
            line = self._lines[end]
            depth += len(_TABLE_OPEN.findall(line)) - len(_TABLE_CLOSE.findall(line))
            if depth <= 0:
                break
        else:
            self._open_table = True
            return None
        rendered = html_to_markdown(
            _HTML_TEXT_MARKUP.sub(
                lambda match: f"\\{match[0]}" if match["literal"] else match[0],
                "\n".join(self._lines[self._index : end + 1]),
            )
        )
        self._index = end + 1
        table = _BlockReader(rendered.splitlines())._pipe_table()
        return table or ("paragraph", plain_text(rendered), {})

    def _pipe_table(self) -> _Found | None:
        """Read a pipe table. A row may have more or fewer cells than the header."""
        lines, start = self._lines, self._index
        if start + 1 >= len(lines) or "|" not in lines[start]:
            return None
        header, separator = _cells(lines[start]), _cells(lines[start + 1])
        if (
            len(separator) != len(header)
            or (len(header) < 2 and not lines[start].lstrip().startswith("|"))
            or not all(_SEPARATOR_CELL.fullmatch(cell.replace(" ", "")) for cell in separator)
        ):
            return None
        rows = [header]
        self._index += 2
        while self._index < len(lines) and "|" in lines[self._index]:
            rows.append(_cells(lines[self._index]))
            self._index += 1
        return _table(rows)

    def _text(self) -> _Found:
        """Read a heading, or the lines up to the next blank line or other block."""
        line = _QUOTE.sub("", self._lines[self._index])
        self._index += 1
        if not line.strip() or _RULE.match(line):
            return "paragraph", "", {}
        heading = _HEADING.match(line.strip())
        if heading is not None:
            title = _one_line(_CLOSING_HASHES.sub("", heading[2]))
            return "heading", title, {"level": len(heading[1])}
        if _LIST_ITEM.match(line):
            return "list", self._list(line), {}
        body = "\n".join([line.strip(), *self._paragraph_lines()])
        if _FOOTNOTE.match(line):
            return "footnote", plain_text(_FOOTNOTE.sub(r"[\1] ", body)), {}
        return "paragraph", plain_text(body), {}

    def _paragraph_lines(self) -> Iterator[str]:
        """Take the lines that continue a paragraph."""
        while self._index < len(self._lines):
            line = _QUOTE.sub("", self._lines[self._index])
            if self._starts_block(line) or _LIST_START.match(line) or _FOOTNOTE.match(line):
                return
            self._index += 1
            yield line.strip()

    def _list(self, first: str) -> str:
        """Take a list with its nested items, which blank lines may separate."""
        items = [first.rstrip()]
        while self._index < len(self._lines):
            following = self._index
            while following < len(self._lines) and not self._lines[following].strip():
                following += 1
            if following == len(self._lines):
                break
            line = _QUOTE.sub("", self._lines[following])
            after_blank = following > self._index
            if self._starts_block(line, at=following) or (
                after_blank and not _LIST_ITEM.match(line) and _indent(line) < 2
            ):
                break
            self._index = following + 1
            items.append(line.rstrip())
        return "\n".join(plain_text(item) for item in items)

    def _starts_block(self, line: str, *, at: int | None = None) -> bool:
        """Tell whether ``line`` ends the text before it."""
        stripped = line.strip()
        return (
            not stripped
            or _FENCE.match(stripped) is not None
            or _HEADING.match(stripped) is not None
            or _RULE.match(line) is not None
            or (not self._open_table and _TABLE_OPEN.match(stripped) is not None)
            or self._is_separator((self._index if at is None else at) + 1)
        )

    def _is_separator(self, index: int) -> bool:
        """Tell whether the line at ``index`` separates a pipe table's header from its rows."""
        if index >= len(self._lines) or "|" not in self._lines[index]:
            return False
        cells = _cells(self._lines[index])
        return all(_SEPARATOR_CELL.fullmatch(cell.replace(" ", "")) for cell in cells)


type _Found = tuple[ElementType, str, dict[str, object]]


def _table(rows: list[list[str]]) -> _Found:
    """Clean the cells, and drop empty rows and the empty header of a table without one."""
    cleaned = [[_one_line(cell) for cell in row] for row in rows]
    has_header = any(cleaned[0])
    filled = [row for row in cleaned if any(row)]
    if not filled:
        return "table", "", {}
    columns = max(map(len, filled))
    padded = [[*row, *[""] * (columns - len(row))] for row in filled]
    return (
        "table",
        "\n".join("\t".join(row) for row in padded),
        {
            "rows": len(padded),
            "columns": columns,
            "header_rows": int(has_header),
            "table_format": "markdown",
        },
    )


def _cells(line: str) -> list[str]:
    """Split one table row at the pipes that are not escaped."""
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith(r"\|"):
        row = row[:-1]
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row)]


def _indent(line: str) -> int:
    """Return the indentation in columns. A tab counts as four (CommonMark)."""
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def _closes_fence(line: str, opener: str, opener_indent: int) -> bool:
    """Tell whether ``line`` closes the block ``opener`` started (CommonMark).

    The closing run uses the opener's character, is at least as long, and is
    followed only by whitespace. It may be indented at most three columns more
    than the opener. CommonMark measures both from the enclosing container, and
    measuring from the opener keeps a fence inside a list item closable without
    tracking list structure.
    """
    if _indent(line) > opener_indent + 3:
        return False
    stripped = line.strip()
    run = len(stripped) - len(stripped.lstrip(opener[0]))
    return run >= len(opener) and not stripped[run:].strip()
