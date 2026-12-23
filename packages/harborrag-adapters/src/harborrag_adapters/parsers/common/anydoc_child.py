"""Runs AnyDoc on one file in a process of its own, within a memory limit.

``anydoc.py`` starts this file as a script and sends the document on standard
input. A few kilobytes can make AnyDoc write gigabytes of text, by listing one
slide or sheet thousands of times, and Python cannot stop a library call. The
system can stop a process. Nothing here imports HarborRAG, which keeps the start
at a few hundredths of a second.

The answer is one line with an outcome, then the Markdown or a short reason.
The reason never quotes AnyDoc's message, which can name an embedded file.
"""

from __future__ import annotations

import contextlib
import sys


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
    except anydoc.EncryptedError:
        return "encrypted", ""
    except anydoc.UnsupportedError:
        return "unsupported", ""
    except (anydoc.ConvertError, MemoryError) as error:
        return "failed", type(error).__name__
    if len(markdown) > max_characters:
        return "too long", ""
    return "converted", markdown


if __name__ == "__main__":
    main()
