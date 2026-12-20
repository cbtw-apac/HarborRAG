"""Prove the shared output schema fragments actually reject violations.

A schema that only validates top-level keys and container types (``{"type": "array"}``
with no ``items``) accepts anything inside. These tests construct a minimal valid
instance for each fragment, then mutate it one violation at a time -- an unexpected
extra key, a missing required key, an out-of-enum value -- and assert the validator
now rejects it. Passing the valid instance alone would not prove the schema is strict;
a loose schema passes valid instances too.
"""

from __future__ import annotations

import pytest
from jsonschema.exceptions import ValidationError
from jsonschema.validators import validator_for

from harborrag_core.invariants import HarborInvariantError
from harborrag_engine.tools.base import BaseTool, ToolSpec
from harborrag_engine.tools.output_schemas import (
    GRAPH_SEARCH_DIAGNOSTICS_SCHEMA,
    NODE_SCHEMA,
    PATH_SCHEMA,
    RELATION_SCHEMA,
    RETRIEVAL_DIAGNOSTICS_SCHEMA,
    RETRIEVAL_RESULT_SCHEMA,
    TRIPLET_SCHEMA,
)
from harborrag_mcp_server.server.server import McpServer

pytestmark = pytest.mark.unit


def _validator(schema: dict[str, object]):
    validator_type = validator_for(schema)
    validator_type.check_schema(schema)
    return validator_type(schema)


VALID_NODE = {"node_key": "chunk:1", "node_kind": "Chunk", "entity_type": "chunk"}
VALID_RELATION = {
    "relation_id": "relation:1",
    "relation_type": "has_chunk",
    "source_node_key": "structure:1",
    "target_node_key": "chunk:1",
    "origin": "structural",
}


@pytest.mark.parametrize(
    "instance",
    [
        {**VALID_NODE, "unexpected": "field"},
        {**VALID_NODE, "node_kind": "NotARealKind"},
        {k: v for k, v in VALID_NODE.items() if k != "entity_type"},
    ],
)
def test_node_schema_rejects_violations(instance) -> None:
    with pytest.raises(ValidationError):
        _validator(NODE_SCHEMA).validate(instance)


def test_node_schema_accepts_the_valid_shape() -> None:
    _validator(NODE_SCHEMA).validate(VALID_NODE)
    _validator(NODE_SCHEMA).validate({**VALID_NODE, "title": "Some Title"})


@pytest.mark.parametrize(
    "instance",
    [
        {**VALID_RELATION, "unexpected": "field"},
        {**VALID_RELATION, "relation_type": "mentions"},  # reserved, never projected
        {k: v for k, v in VALID_RELATION.items() if k != "target_node_key"},
    ],
)
def test_relation_schema_rejects_violations(instance) -> None:
    with pytest.raises(ValidationError):
        _validator(RELATION_SCHEMA).validate(instance)


@pytest.mark.parametrize(
    "instance",
    [
        {"subject": VALID_NODE, "predicate": "has_chunk", "object": VALID_NODE, "extra": 1},
        {
            "subject": {**VALID_NODE, "unexpected": "x"},
            "predicate": "has_chunk",
            "object": VALID_NODE,
        },
        {"subject": VALID_NODE, "predicate": "has_chunk"},
    ],
)
def test_triplet_schema_rejects_violations(instance) -> None:
    with pytest.raises(ValidationError):
        _validator(TRIPLET_SCHEMA).validate(instance)


def test_path_schema_rejects_too_few_nodes_or_relations() -> None:
    with pytest.raises(ValidationError):
        _validator(PATH_SCHEMA).validate({"nodes": [VALID_NODE], "relations": []})


def test_graph_search_diagnostics_schema_rejects_a_missing_or_extra_field() -> None:
    valid = {
        "candidate_count": 1,
        "accepted_count": 1,
        "stale_count": 0,
        "unpublished_count": 0,
        "projection_truncated": False,
    }
    _validator(GRAPH_SEARCH_DIAGNOSTICS_SCHEMA).validate(valid)
    with pytest.raises(ValidationError):
        _validator(GRAPH_SEARCH_DIAGNOSTICS_SCHEMA).validate({**valid, "extra_count": 1})
    with pytest.raises(ValidationError):
        _validator(GRAPH_SEARCH_DIAGNOSTICS_SCHEMA).validate(
            {k: v for k, v in valid.items() if k != "stale_count"}
        )


def test_retrieval_result_schema_rejects_an_unlisted_metadata_key() -> None:
    """vector_search trims bookkeeping keys from its output, so the schema refuses them."""
    valid = {
        "id": "chunk:1",
        "text": "content",
        "score": 0.9,
        "document": None,
        "metadata": {
            "document_id": "doc-1",
            "document_version_id": "version-1",
            "chunk_kind": ["text"],
            "connector_type": "local",
            "citation_locator": {},
            "document_title": "Document One",
            "section_path": ["Section 1"],
            "issue_key": "DEMO-1",
        },
    }
    _validator(RETRIEVAL_RESULT_SCHEMA).validate(valid)
    trimmed = {**valid, "metadata": {**valid["metadata"], "retrieval_source": "qdrant"}}
    with pytest.raises(ValidationError):
        _validator(RETRIEVAL_RESULT_SCHEMA).validate(trimmed)
    invalid = {**valid, "metadata": {**valid["metadata"], "unlisted": "value"}}
    with pytest.raises(ValidationError):
        _validator(RETRIEVAL_RESULT_SCHEMA).validate(invalid)


def test_retrieval_diagnostics_schema_rejects_a_malformed_graph_document() -> None:
    valid = {
        "candidate_hits": 1,
        "stale_candidates": 0,
        "unpublished_candidates": 0,
        "malformed_candidates": 0,
        "search_window": 1,
        "graph_nodes": 0,
        "graph_relations": 0,
        "graph_truncated": False,
        "duration_ms": 1.0,
        "graph_documents": [],
    }
    _validator(RETRIEVAL_DIAGNOSTICS_SCHEMA).validate(valid)
    malformed = {
        **valid,
        "graph_documents": [{"document_id": "doc-1"}],  # missing title/sections/related_results
    }
    with pytest.raises(ValidationError):
        _validator(RETRIEVAL_DIAGNOSTICS_SCHEMA).validate(malformed)


def test_server_rejects_a_registered_tool_with_no_output_schema() -> None:
    class UndocumentedTool(BaseTool):
        spec = ToolSpec("undocumented", "undocumented")

        async def call(self, arguments, *, principal_id):
            return {"ok": True}

    with pytest.raises(HarborInvariantError, match="undocumented"):
        McpServer(tools=[UndocumentedTool()])


def test_default_tool_registry_all_declare_an_output_schema() -> None:
    server = McpServer()
    assert server.tools is not None
    for tool in server.tools:
        assert tool.spec.output_schema is not None, tool.spec.name


def _references(value: object) -> list[str]:
    if isinstance(value, list):
        return [ref for item in value for ref in _references(item)]
    if not isinstance(value, dict):
        return []
    own = [value["$ref"]] if "$ref" in value else []
    return own + [ref for item in value.values() for ref in _references(item)]


def test_default_tool_registry_schemas_carry_no_unresolved_references() -> None:
    """Fragments sit far from any ``$defs``, so a ``$ref`` there breaks the whole tool.

    An MCP client resolves a ``#/$defs/...`` pointer against the tool root and
    rejects the tool when it does not resolve.
    """
    server = McpServer()
    assert server.tools is not None
    for tool in server.tools:
        for schema in (tool.spec.input_schema, tool.spec.output_schema):
            assert _references(schema) == [], tool.spec.name


def test_node_schema_accepts_a_summary_card_with_attributes() -> None:
    node = {
        **VALID_NODE,
        "summary": {
            "status": "current",
            "card": {
                "description": "A backend candidate.",
                "attributes": [{"name": "stage", "values": ["placed"]}],
            },
        },
    }
    _validator(NODE_SCHEMA).validate(node)
    node["summary"]["card"]["attributes"][0]["unexpected"] = True
    with pytest.raises(ValidationError):
        _validator(NODE_SCHEMA).validate(node)
