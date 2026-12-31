"""Runs AnyDoc on one file in a process of its own, within a memory limit.

``anydoc.py`` starts this file as a script and sends the document on standard
input. A few kilobytes can make AnyDoc write gigabytes of text, by listing one
slide or sheet thousands of times, and Python cannot stop a library call. The
system can stop a process. Nothing here imports HarborRAG, which keeps the start
at a few hundredths of a second.

AnyDoc leaves out the page headers and footers of a Word file, where a resume often
holds its only name and address. They are read here, within the same limits.

The answer is one line with an outcome, then the Markdown or a short reason.
The reason never quotes AnyDoc's message, which can name an embedded file.
"""

from __future__ import annotations

import contextlib
import re
import string
import sys
import zipfile
import zlib
from collections.abc import Iterator
from io import BytesIO
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PARAGRAPH, _TEXT = f"{_WORD}p", f"{_WORD}t"
_GAPS = frozenset({f"{_WORD}tab", f"{_WORD}br", f"{_WORD}cr"})
_MARKDOWN_ESCAPES = str.maketrans({mark: f"\\{mark}" for mark in string.punctuation})
_UNREADABLE_PART = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    OSError,
    RuntimeError,
    SyntaxError,
    ValueError,
)
"""What reading a damaged or crafted part raises; an XML error is a ``SyntaxError``."""


def main() -> None:
    """Read the document, convert it and write the answer."""
    memory_bytes, max_characters, formats = sys.argv[1:]
    _limit_memory(int(memory_bytes))
    outcome, text = _convert(
        sys.stdin.buffer.read(),
        formats=frozenset(formats.split(",")),
        max_characters=int(max_characters),
    )
    sys.stdout.buffer.write(f"{outcome}\n{text}".encode())


def _limit_memory(size: int) -> None:
    """Let the system refuse memory beyond ``size`` bytes, where it can (Linux)."""
    with contextlib.suppress(ImportError, OSError, ValueError):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (size, size))


def _convert(data: bytes, *, formats: frozenset[str], max_characters: int) -> tuple[str, str]:
    """Convert a file whose content, not its name, says which format it has."""
    import anydoc

    try:
        found = anydoc.format_from_bytes(data)
        if found is not None and found not in formats:
            return "unsupported", found
        markdown = anydoc.to_markdown_bytes(data, found)
        if found == "docx":
            markdown = _with_page_headers(data, markdown)
    except anydoc.EncryptedError:
        return "encrypted", ""
    except anydoc.UnsupportedError:
        return "unsupported", ""
    except (anydoc.ConvertError, MemoryError, *_UNREADABLE_PART) as error:
        return "failed", type(error).__name__
    if len(markdown) > max_characters:
        return "too long", ""
    return "converted", markdown


def _with_page_headers(data: bytes, body: str) -> str:
    """Put the text of a Word file's page headers before its Markdown, and the footers after."""
    with zipfile.ZipFile(BytesIO(data)) as package:
        header = _part_paragraphs(package, r"word/header\d*\.xml")
        footer = _part_paragraphs(package, r"word/footer\d*\.xml")
    return "\n\n".join([*header, body, *footer])


def _part_paragraphs(package: zipfile.ZipFile, name: str) -> list[str]:
    """Return the paragraphs of the parts so named as Markdown, each text once.

    A Word file repeats a header in one part per section and page kind.
    """
    from defusedxml.ElementTree import fromstring

    parts = (part for part in package.namelist() if re.fullmatch(name, part))
    texts = (
        " ".join("".join(_own_text(paragraph)).split())
        for part in parts
        for paragraph in fromstring(package.read(part)).iter(_PARAGRAPH)
    )
    return [text.translate(_MARKDOWN_ESCAPES) for text in dict.fromkeys(texts) if text]


def _own_text(element: Element) -> Iterator[str]:
    """Yield the text of a paragraph without that of the text boxes inside it."""
    for child in element:
        if child.tag == _TEXT:
            yield child.text or ""
        elif child.tag in _GAPS:
            yield " "
        elif child.tag != _PARAGRAPH:
            yield from _own_text(child)


if __name__ == "__main__":
    main()
