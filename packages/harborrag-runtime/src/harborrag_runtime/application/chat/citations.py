"""Number an answer's citations by first appearance and describe each cited passage.

The model cites passage ``k`` of its prompt as ``[k]``, or several as ``[k, m]`` or
``[k-m]``. The caller sees ``[n]``, where ``n`` counts the passages in the order the
answer first cites them, one number per bracket, so every citation is cited. A marker
whose every number names a passage in scope is rewritten; one that looks like a
citation but names no retrieved passage -- an invented ``[7]`` when only 3 were
retrieved -- or names a passage retrieval should never have handed to this turn, is
dropped from the answer and counted in ``dropped``. Every other bracket is left as
written: a year such as ``[2024]``, anything with the number 0 such as ``[0, 1]``
(passages start at 1), a list or range glued to a word such as ``m[1, 2]``, and anything
inside inline code or a fenced code block.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from harborrag_core.domain.retrieval import RetrievalResult
from harborrag_core.security.citation_links import safe_citation_uri
from harborrag_runtime.memory.messages import CitationRecord
from harborrag_runtime.observability.chat_telemetry import CitationCheck

from .presenters import display_text

SNIPPET_LIMIT = 300
_MAX_RANGE = 20
_MAX_CITED_NUMBER = 100
_ITEM = r"\d{1,4}(?:\s*[-–]\s*\d{1,4})?"
_MARKER = re.compile(rf"\[\s*({_ITEM}(?:\s*,\s*{_ITEM})*)\s*\]")
_HELD = re.compile(r"(?:\s*\[[\d\s,\-–]*|\s+|`+)$")
_BRACKET_BREAK = re.compile(r"[^\d\s,\-–]")
_CODE_DELIMITER = re.compile(r"`+")
_LIST_OR_RANGE = re.compile(r"[,\-–]")
_ELLIPSIS = "…"


class CitationNumbering:
    """Rewrite one answer's markers as it arrives, in one piece or many.

    ``feed`` returns the text that can be shown so far; a marker or a run of backticks
    split across pieces, and the whitespace before it, is held back until it closes.
    ``finish`` returns what is left. The concatenated output is the answer as stored and
    returned.

    Args:
        passages: The passages of the prompt, in the order the model saw them.
        allowed_source_scopes: The source scopes this turn may cite, as a defense in
            depth against a passage retrieval should already have excluded. ``None``
            trusts every passage handed in (the turn reads the whole tenant, or the
            caller does not track source scopes).
    """

    def __init__(
        self,
        passages: Sequence[RetrievalResult],
        *,
        allowed_source_scopes: frozenset[str] | None = None,
    ) -> None:
        """Track pending markers and first-use numbering for one answer."""
        self._passages = tuple(passages)
        self._allowed_source_scopes = allowed_source_scopes
        self._numbers: dict[int, int] = {}
        self._pending = ""
        self._marker_parts: list[str] = []
        self._code_delimiter = ""
        self._previous = ""
        self._dangling = 0

    def feed(self, text: str) -> str:
        """Return the renumbered text that no later piece can change.

        An unclosed ``[...`` of any length is held across calls; once open, a later
        call only scans its own new piece for what closes or disqualifies it, not
        the whole held marker again, so a long one costs no more than a short one.
        """
        if self._marker_parts:
            end = _BRACKET_BREAK.search(text)
            if end is None:
                self._marker_parts.append(text)
                return ""
            # A closing "]" belongs with what it closes. Anything else -- another
            # "[" starting a marker of its own, a backtick run, plain text -- was
            # never part of this one and must be fed again, whole, on its own.
            split = end.start() + 1 if text[end.start()] == "]" else end.start()
            self._marker_parts.append(text[:split])
            resolved = self._rewrite("".join(self._marker_parts))
            self._marker_parts.clear()
            return resolved + self.feed(text[split:])
        buffered = self._pending + text
        held = _HELD.search(buffered)
        cut = held.start() if held else len(buffered)
        self._pending = buffered[cut:]
        if "[" in self._pending:
            self._marker_parts.append(self._pending)
            self._pending = ""
        return self._rewrite(buffered[:cut])

    def finish(self) -> str:
        """Return the held-back rest of the answer."""
        rest, self._pending = self._pending, ""
        if self._marker_parts:
            rest = "".join(self._marker_parts)
            self._marker_parts.clear()
        return self._rewrite(rest)

    def citations(self) -> tuple[CitationRecord, ...]:
        """Return the cited passages, ``n`` ascending."""
        order = sorted(self._numbers.items(), key=lambda item: item[1])
        return tuple(citation_record(n, self._passages[index - 1]) for index, n in order)

    @property
    def dropped(self) -> int:
        """How many markers looked like a citation but named no retrieved passage."""
        return self._dangling

    def check(self) -> CitationCheck | None:
        """Judge the citations of the answer fed so far.

        Returns:
            None when the answer had no passages to cite. ``FAILED`` when it cites
            none of them, ``PARTIAL`` when it also has markers that name no passage,
            and ``PASSED`` otherwise. A bracket left as written, such as a year or
            ``[0, 1]``, is not taken for a marker.
        """
        if not self._passages:
            return None
        if not self._numbers:
            return CitationCheck.FAILED
        return CitationCheck.PARTIAL if self._dangling else CitationCheck.PASSED

    def _rewrite(self, text: str) -> str:
        """Renumber the markers of ``text`` that lie outside code, carrying code state on."""
        pieces: list[str] = []
        start = 0
        for delimiter in _CODE_DELIMITER.finditer(text):
            pieces.append(self._rewrite_prose(text[start : delimiter.start()], text, start))
            pieces.append(delimiter.group())
            self._toggle_code(delimiter.group())
            start = delimiter.end()
        pieces.append(self._rewrite_prose(text[start:], text, start))
        self._previous = (self._previous + text)[-1:]
        return "".join(pieces)

    def _rewrite_prose(self, segment: str, text: str, start: int) -> str:
        """Renumber ``segment``, which starts at ``start`` in ``text``, unless it is code."""
        if self._code_delimiter:
            return segment
        before = text[start - 1] if start else self._previous
        return _MARKER.sub(self._renumber, before + segment)[len(before) :]

    def _toggle_code(self, delimiter: str) -> None:
        """Open code at a backtick run, or close it at a run of the same length."""
        if not self._code_delimiter:
            self._code_delimiter = delimiter
        elif delimiter == self._code_delimiter:
            self._code_delimiter = ""

    def _renumber(self, marker: re.Match[str]) -> str:
        """Rewrite one marker that names passages, drop one invented, keep every other."""
        if _is_subscript(marker):
            return marker.group(0)
        indexes = self._indexes(marker.group(1))
        if indexes is None:
            if _looks_cited(marker.group(1)):
                self._dangling += 1
                return ""
            return marker.group(0)
        numbers = [self._numbers.setdefault(index, len(self._numbers) + 1) for index in indexes]
        return "".join(f"[{number}]" for number in dict.fromkeys(numbers))

    def _indexes(self, items: str) -> list[int] | None:
        """Return the passage indexes a marker names, in order, or None when one names none."""
        indexes: list[int] = []
        for item in items.split(","):
            first, _, last = item.replace("–", "-").partition("-")
            low = int(first)
            high = int(last) if last.strip() else low
            if not (1 <= low <= high <= len(self._passages) and high - low < _MAX_RANGE):
                return None
            for index in range(low, high + 1):
                if self._out_of_scope(index):
                    return None
                indexes.append(index)
        return indexes

    def _out_of_scope(self, index: int) -> bool:
        """Whether passage ``index`` sits outside the source scopes this turn may cite."""
        if self._allowed_source_scopes is None:
            return False
        scope_id = self._passages[index - 1].metadata.get("source_scope_id")
        return not isinstance(scope_id, str) or scope_id not in self._allowed_source_scopes


def _looks_cited(items: str) -> bool:
    """Whether every number in a marker could be a passage number, which starts at 1."""
    numbers = re.findall(r"\d+", items)
    return all(1 <= int(number) <= _MAX_CITED_NUMBER for number in numbers)


def _is_subscript(marker: re.Match[str]) -> bool:
    """Whether a list or range in brackets is glued to the word before it, as in ``m[1, 2]``.

    A single number glued to a word, as in ``capital[1]``, is still a citation.
    """
    before = marker.string[marker.start() - 1 : marker.start()]
    glued = before.isalnum() or before == "_"
    return glued and _LIST_OR_RANGE.search(marker.group(1)) is not None


def citation_record(n: int, result: RetrievalResult) -> CitationRecord:
    """Describe one cited passage as the explorer ``Citation``."""
    metadata = result.metadata
    document_id = str(metadata.get("document_id", ""))
    locator = metadata.get("citation_locator")
    page = locator.get("page_start") if isinstance(locator, dict) else None
    document_version_id = metadata.get("document_version_id")
    document_kind = metadata.get("document_kind")
    section_path = metadata.get("section_path")
    source_item_id = metadata.get("source_item_id")
    return CitationRecord(
        n=n,
        chunk_id=result.id,
        document_id=document_id,
        title=display_text(metadata.get("document_title"), 256)
        or display_text(document_id, 128)
        or "Untitled document",
        snippet=snippet(result.text),
        url=safe_citation_uri(locator.get("uri") if isinstance(locator, dict) else None),
        page=page if isinstance(page, int) and not isinstance(page, bool) else None,
        document_version_id=document_version_id if isinstance(document_version_id, str) else None,
        document_kind=document_kind if isinstance(document_kind, str) and document_kind else None,
        section_path=list(section_path) if isinstance(section_path, list) else [],
        source_item_id=source_item_id if isinstance(source_item_id, str) else None,
    )


def snippet(text: str) -> str:
    """Collapse the passage's whitespace and cut it to ``SNIPPET_LIMIT`` characters."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= SNIPPET_LIMIT:
        return collapsed
    return collapsed[: SNIPPET_LIMIT - len(_ELLIPSIS)].rstrip() + _ELLIPSIS
