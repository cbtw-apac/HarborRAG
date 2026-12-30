"""Exact contracts for the additional MCP reader tools."""

from __future__ import annotations

from harborrag_core.contracts.reader import (
    DOCUMENT_CONTEXT_CHUNK_FIELDS,
    DOCUMENT_CONTEXT_LIMIT,
    DOCUMENT_CONTEXT_OUTCOMES,
    EVIDENCE_AVAILABILITIES,
    EVIDENCE_BATCH_LIMIT,
    EVIDENCE_ITEM_FIELDS,
    SOURCE_CONNECTOR_FILTER_LIMIT,
    SOURCE_LIST_LIMIT,
)
from harborrag_core.contracts.tools import ToolBehavior

from .base import ToolSpec
from .document_ref_schema import NULLABLE_DOCUMENT_REF_SCHEMA
from .retrieval_inputs import TENANT_PROPERTY, success_or_failure_schema

CONTRACT_REVISION = "reader-v1"

_COMPLETION = {
    "type": "object",
    "required": ["complete", "reasons"],
    "properties": {
        "complete": {"type": "boolean"},
        "reasons": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
    },
    "additionalProperties": False,
}
_CITATION = {"type": "object"}
_SECTION_PATH = {"type": "array", "items": {"type": "string"}, "maxItems": 50}
_CHUNK_KINDS = {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 10}
"""Kinds of content a chunk holds, its own kind first, such as text and table."""
_CONTEXT_DOCUMENT_TITLE = {"type": ["string", "null"]}
"""Title taken from the window's own chunks, so it costs no extra read.

It is null when no chunk was read (unavailable, version_changed, past the end).
A refused read discloses nothing about the document beyond its outcome.
"""
_ENTITY_FACETS = {
    "type": "array",
    "maxItems": 12,
    "items": {
        "type": "object",
        "required": ["name", "type", "field"],
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "type": {"type": "string", "enum": ["text", "integer"]},
            "field": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    },
}
"""The closed facet vocabulary find_entities filters a source's entities by.

It is empty when the source declares none, which is the common case.
"""


def reader_success_schema(properties: dict[str, object], required: list[str]) -> dict[str, object]:
    """Wrap a reader tool's output properties in the shared success envelope."""
    return success_or_failure_schema(
        {
            "type": "object",
            "required": ["ok", "request_id", "contract_revision", *required, "completion"],
            "properties": {
                "ok": {"const": True},
                "request_id": {"type": "string", "minLength": 1},
                "contract_revision": {"const": CONTRACT_REVISION},
                **properties,
                "completion": _COMPLETION,
            },
            "additionalProperties": False,
        }
    )


_EVIDENCE_ITEM_INPUT = {
    "type": "object",
    "required": ["chunk_id"],
    "properties": {
        "chunk_id": {"type": "string", "minLength": 1, "maxLength": 256},
        "expected_document_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "expected_document_version_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
        },
    },
    "additionalProperties": False,
}
EVIDENCE_ITEM_SCHEMA = {
    "type": "object",
    "required": list(EVIDENCE_ITEM_FIELDS),
    "properties": {
        "chunk_id": {"type": "string", "minLength": 1},
        "availability": {
            "type": "string",
            "enum": list(EVIDENCE_AVAILABILITIES),
        },
        "text": {"type": ["string", "null"]},
        "document_id": {"type": ["string", "null"]},
        "document_version_id": {"type": ["string", "null"]},
        "document_title": {"type": ["string", "null"]},
        "source_scope_id": {"type": ["string", "null"]},
        "connector_type": {"type": ["string", "null"]},
        "chunk_kind": _CHUNK_KINDS,
        "ordinal": {"type": ["integer", "null"]},
        "section_path": _SECTION_PATH,
        "citation_locator": _CITATION,
        "document": NULLABLE_DOCUMENT_REF_SCHEMA,
    },
    "additionalProperties": False,
}

FETCH_EVIDENCE_SPEC = ToolSpec(
    "fetch_evidence",
    "Fetch up to ten exact current chunks from immutable evidence artifacts. Pass chunk IDs "
    "returned by vector_search and expected document/version IDs when known. Each item is "
    "reauthorized and never silently replaced by a newer version.",
    {
        "type": "object",
        "required": ["items"],
        "properties": {
            "tenant_id": TENANT_PROPERTY,
            "items": {
                "type": "array",
                "items": _EVIDENCE_ITEM_INPUT,
                "minItems": 1,
                "maxItems": EVIDENCE_BATCH_LIMIT,
            },
        },
        "additionalProperties": False,
    },
    output_schema=reader_success_schema(
        {
            "items": {
                "type": "array",
                "items": EVIDENCE_ITEM_SCHEMA,
                "maxItems": EVIDENCE_BATCH_LIMIT,
            }
        },
        ["items"],
    ),
    behavior=ToolBehavior(read_only=True, idempotent=True),
)

_CONTEXT_CHUNK = {
    "type": "object",
    "required": list(DOCUMENT_CONTEXT_CHUNK_FIELDS),
    "properties": {
        "chunk_id": {"type": "string", "minLength": 1},
        "ordinal": {"type": "integer", "minimum": 0},
        "record_kind": {"type": "string", "enum": ["evidence"]},
        "text": {"type": "string"},
        "chunk_kind": {**_CHUNK_KINDS, "minItems": 1},
        "section_path": _SECTION_PATH,
        "citation_locator": _CITATION,
        "document": NULLABLE_DOCUMENT_REF_SCHEMA,
    },
    "additionalProperties": False,
}

GET_DOCUMENT_CONTEXT_SPEC = ToolSpec(
    "get_document_context",
    "Read an ordered, bounded window of chunks from one active document. Anchor by exact "
    "chunk or section path, and continue only with the opaque cursor returned by this tool. "
    "Returns the document title with the window. A publication change is reported "
    "explicitly; historical versions are not substituted.",
    {
        "type": "object",
        "required": ["document_id"],
        "properties": {
            "tenant_id": TENANT_PROPERTY,
            "document_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "expected_document_version_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "anchor_chunk_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "anchor_section_path": _SECTION_PATH,
            "cursor": {"type": "string", "pattern": "^cur_"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": DOCUMENT_CONTEXT_LIMIT,
                "default": DOCUMENT_CONTEXT_LIMIT,
            },
            "include_outline": {"type": "boolean", "default": False},
        },
        "allOf": [
            {"not": {"required": ["anchor_chunk_id", "anchor_section_path"]}},
        ],
        "additionalProperties": False,
    },
    output_schema=reader_success_schema(
        {
            "outcome": {
                "type": "string",
                "enum": list(DOCUMENT_CONTEXT_OUTCOMES),
            },
            "document_id": {"type": "string", "minLength": 1},
            "document_version_id": {"type": ["string", "null"]},
            "document_title": _CONTEXT_DOCUMENT_TITLE,
            "chunks": {
                "type": "array",
                "items": _CONTEXT_CHUNK,
                "maxItems": DOCUMENT_CONTEXT_LIMIT,
            },
            "outline": {
                "type": "array",
                "items": _SECTION_PATH,
                "maxItems": DOCUMENT_CONTEXT_LIMIT,
            },
            "outline_complete": {"type": "boolean"},
            "next_cursor": {"type": ["string", "null"]},
        },
        [
            "outcome",
            "document_id",
            "document_version_id",
            "document_title",
            "chunks",
            "outline",
            "outline_complete",
            "next_cursor",
        ],
    ),
    behavior=ToolBehavior(read_only=True, idempotent=True),
)

_SOURCE_LABELS = {
    "type": ["object", "null"],
    "description": "Tenant, project and source of this source's documents. Pass project_id "
    "and source_id in vector_search's project_ids and source_ids to narrow a search.",
    "required": ["tenant_id", "project_id", "source_id"],
    "properties": {
        "tenant_id": {
            "type": "string",
            "minLength": 1,
            "description": "Tenant of the source's documents.",
        },
        "project_id": {
            "type": "string",
            "minLength": 1,
            "description": "A value for vector_search's project_ids. Not filters.project_id, "
            "a connector's own project field.",
        },
        "source_id": {
            "type": "string",
            "minLength": 1,
            "description": "A value for vector_search's source_ids. Not this source's "
            "source_id, which is its source-scope ID.",
        },
    },
    "additionalProperties": False,
}
"""Tenant, project and source of a listed source's documents: the IDs narrowing takes."""

_SOURCE = {
    "type": "object",
    "required": [
        "source_id",
        "name",
        "connector_type",
        "ingestion_state",
        "last_source_check_at",
        "last_successful_source_check_at",
        "last_successful_ingestion_at",
        "active_document_count",
    ],
    "properties": {
        "source_id": {
            "type": "string",
            "minLength": 1,
            "description": "Source-scope ID: the source_scope_id filter of vector_search. "
            "To narrow vector_search with source_ids, pass labels.source_id instead.",
        },
        "name": {"type": "string", "minLength": 1},
        "connector_type": {"type": "string", "minLength": 1},
        "ingestion_state": {"type": ["string", "null"]},
        "last_source_check_at": {"type": ["string", "null"], "format": "date-time"},
        "last_successful_source_check_at": {
            "type": ["string", "null"],
            "format": "date-time",
        },
        "last_successful_ingestion_at": {
            "type": ["string", "null"],
            "format": "date-time",
        },
        "active_document_count": {"type": "integer", "minimum": 0},
        "entity_facets": _ENTITY_FACETS,
        "entity_summaries": {
            "type": ["string", "null"],
            "enum": ["disabled", "idle", "queued", "running", "blocked", "failed", None],
        },
        "labels": _SOURCE_LABELS,
    },
    "additionalProperties": False,
}

LIST_SOURCES_SPEC = ToolSpec(
    "list_sources",
    "List the sources your key's grants reach that hold labelled published documents, "
    "with safe connector and freshness metadata. Each source's labels name the tenant, "
    "project and source of its documents: pass labels.project_id and labels.source_id in "
    "vector_search's project_ids and source_ids to narrow a search. source_id is the "
    "source-scope ID that vector_search's source_scope_id filter takes. Connection "
    "configuration and storage addresses are excluded.",
    {
        "type": "object",
        "properties": {
            "tenant_id": TENANT_PROPERTY,
            "source_ids": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": SOURCE_LIST_LIMIT,
                "uniqueItems": True,
                "description": "Source-scope IDs to list, the source_id values this tool "
                "returns. Not the labels.source_id values vector_search's source_ids take.",
            },
            "connector_types": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": SOURCE_CONNECTOR_FILTER_LIMIT,
                "uniqueItems": True,
            },
            "cursor": {"type": "string", "pattern": "^cur_"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": SOURCE_LIST_LIMIT,
                "default": SOURCE_LIST_LIMIT,
            },
        },
        "additionalProperties": False,
    },
    output_schema=reader_success_schema(
        {
            "sources": {
                "type": "array",
                "items": _SOURCE,
                "maxItems": SOURCE_LIST_LIMIT,
            },
            "next_cursor": {"type": ["string", "null"]},
        },
        ["sources", "next_cursor"],
    ),
    behavior=ToolBehavior(read_only=True, idempotent=True),
)

_RESOLVED_NODE = {
    "type": "object",
    "required": [
        "node_key",
        "title",
        "node_kind",
        "entity_type",
        "source_id",
        "content_availability",
    ],
    "properties": {
        "node_key": {"type": "string", "minLength": 1},
        "title": {"type": ["string", "null"]},
        "node_kind": {"type": "string", "minLength": 1},
        "entity_type": {"type": "string", "minLength": 1},
        "source_id": {"type": ["string", "null"]},
        "content_availability": {
            "type": "string",
            "enum": ["evidence", "document_context", "unknown"],
        },
    },
    "additionalProperties": False,
}

RESOLVE_GRAPH_NODES_SPEC = ToolSpec(
    "resolve_graph_nodes",
    "Resolve an exact node key, provider ID, or title to explicit authorized graph node "
    "candidates. Use returned node_key values in graph traversal tools. Results preserve "
    "ambiguity; fuzzy and partial-title matching are not performed.",
    {
        "type": "object",
        "required": ["selector"],
        "properties": {
            "tenant_id": TENANT_PROPERTY,
            "selector": {
                "type": "object",
                "required": ["kind", "value"],
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["node_key", "provider_id", "exact_title"],
                    },
                    "value": {"type": "string", "minLength": 1, "maxLength": 512},
                },
                "additionalProperties": False,
            },
            "source_ids": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 10,
                "uniqueItems": True,
            },
            "entity_types": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 10,
                "uniqueItems": True,
            },
            "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
        },
        "additionalProperties": False,
    },
    output_schema=reader_success_schema(
        {
            "resolution": {
                "type": "string",
                "enum": ["unique", "ambiguous", "no_match"],
            },
            "candidates": {"type": "array", "items": _RESOLVED_NODE, "maxItems": 10},
        },
        ["resolution", "candidates"],
    ),
    behavior=ToolBehavior(read_only=True, idempotent=True),
)
