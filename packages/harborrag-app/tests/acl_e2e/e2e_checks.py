"""Content and status checks shared by the HTTP ACL suites.

Failures identify the route, source or test key without printing the captured document,
credential, error body or telemetry record.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from copy import copy
from dataclasses import dataclass

import httpx
from e2e_expected import expected_sources
from e2e_target import (
    MUST_FIND,
    READABLE_SOURCES,
    Column,
    content_tokens,
    item_sources,
    leaked_tokens,
    text_sources,
)
from opentelemetry.sdk.trace import ReadableSpan

from harborrag_core.security.canary_corpus import CANARY_CORPUS

UNAVAILABLE = "dependency_unavailable"
MCP_UNAVAILABLE_PREFIX = "unavailable:"
STANDARD_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}
NOTES = tuple(doc for doc in CANARY_CORPUS.documents if not doc.is_canary)


def document_markers(text: str, *, column: Column | None = None) -> set[str]:
    """Identify disallowed canaries and ordinary notes, denying all by default."""
    allowed = READABLE_SOURCES.get(column.value, frozenset()) if column else frozenset()
    tokens = content_tokens(text) if column is None else leaked_tokens(column, text)
    return set(tokens) | {
        f"{doc.source_key}/{doc.name}"
        for doc in NOTES
        if doc.source_key not in allowed and doc.text in text
    }


def assert_sources(cell: tuple[str, str], column: Column, body: Mapping[str, object]) -> None:
    """Check each result and all recognizable document text against the requested scope.

    Each result must name one source. A generated answer can mention several allowed
    sources, or none. Its text must obey the same narrowing as its citations.
    """
    rule = expected_sources(*cell, column)
    if rule is None:
        return
    where = f"{cell[0]} ({cell[1]}) as {column}"
    per_result = item_sources(cell[0], body)
    unnamed = [index for index, sources in enumerate(per_result) if len(sources) != 1]
    assert not unnamed, f"{where}: results {unnamed} name no source or more than one"
    found = frozenset().union(*per_result)
    assert found <= rule.allowed, f"{where} answered from {sorted(found - rule.allowed)}"
    assert rule.required <= found, f"{where} lacks {sorted(rule.required - found)}"

    text = json.dumps(body, ensure_ascii=False)
    allowed_tokens = {s.canary for s in CANARY_CORPUS.sources if s.key in rule.allowed}
    unexpected = (content_tokens(text) - allowed_tokens) | (text_sources(text) - rule.allowed)
    assert not unexpected, f"{where} includes out-of-scope content from {sorted(unexpected)}"


def assert_outage_response(
    response: httpx.Response, *, where: str, allow_cached: bool = False
) -> None:
    """Reject document text and results even in errors or a still-cached success."""
    body = response.json()
    markers = document_markers(json.dumps(body, ensure_ascii=False))
    assert not markers, f"{where} exposed {sorted(markers)}"
    if allow_cached and response.status_code == httpx.codes.OK:
        assert not body.get("items"), f"{where} answered hits"
        return
    assert response.status_code == httpx.codes.SERVICE_UNAVAILABLE, where
    assert "items" not in body, where
    assert body["error"]["code"] == UNAVAILABLE, where


@dataclass(frozen=True, repr=False)
class McpSearch:
    """The error flag and both result channels of one MCP vector search.

    Attributes:
        is_error: Whether the tool reported an error.
        text: Joined text blocks.
        structured: Structured result when present.
    """

    is_error: bool
    text: str
    structured: Mapping[str, object] | None

    def healthy_for(self, key: str) -> bool:
        """Require a readable canary, or an empty success for a caller without grants."""
        if self.is_error or not self.structured or self.structured.get("ok") is not True:
            return False
        hits = self.structured.get("results")
        if not isinstance(hits, list):
            return False
        text = self.text + json.dumps(self.structured, ensure_ascii=False)
        leaked = document_markers(text, column=Column(key))
        assert not leaked, f"MCP search as {key} leaked {sorted(leaked)}"
        if not MUST_FIND[key]:
            return not hits
        return bool(content_tokens(json.dumps(hits, ensure_ascii=False)) & MUST_FIND[key])

    def assert_unavailable(self) -> None:
        """Require an unavailable tool error free of text or structured results."""
        markers = document_markers(self.text)
        assert not markers, f"MCP outage exposed {sorted(markers)}"
        assert self.is_error and self.text.startswith(MCP_UNAVAILABLE_PREFIX), (
            "MCP search did not report an outage"
        )
        assert self.structured is None, "MCP outage returned structured results"


def record_texts(record: logging.LogRecord) -> list[str]:
    """Include the rendered exception and stack alongside arguments and extra fields."""
    extras = [
        value for name, value in record.__dict__.items() if name not in STANDARD_RECORD_FIELDS
    ]
    arguments = record.args if isinstance(record.args, tuple) else (record.args,)
    rendered = logging.Formatter().format(copy(record))
    return [rendered, *map(str, arguments), *map(str, extras)]


def span_texts(span: ReadableSpan) -> list[str]:
    """Collect a span's name, status description, attributes and events."""
    texts = [span.name, span.status.description or "", *map(str, (span.attributes or {}).values())]
    for event in span.events:
        texts.extend([event.name, *map(str, (event.attributes or {}).values())])
    return texts


def telemetry_leaks(texts: list[str], secrets_by_name: Mapping[str, str]) -> set[str]:
    """Name any captured document or credential without returning its value."""
    joined = "\n".join(texts)
    return document_markers(joined) | {
        name for name, value in secrets_by_name.items() if value in joined
    }
