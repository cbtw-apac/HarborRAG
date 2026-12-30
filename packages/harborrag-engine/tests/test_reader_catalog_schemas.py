"""Every reader tool advertises defaults its own schema accepts."""

from __future__ import annotations

import pytest

from harborrag_engine.tools.base import BaseTool
from harborrag_engine.tools.catalog import build_reader_tool_catalog
from harborrag_engine.tools.references import KnowledgeReferenceStore

pytestmark = pytest.mark.unit

_CATALOG = build_reader_tool_catalog(None, KnowledgeReferenceStore())


@pytest.mark.parametrize("tool", _CATALOG, ids=lambda tool: tool.spec.name)
def test_numeric_defaults_are_within_their_bounds(tool: BaseTool) -> None:
    """Each numeric default lies between its own minimum and maximum."""
    properties = tool.spec.input_schema.get("properties", {})
    for field_name, schema in properties.items():
        if not isinstance(schema, dict) or not isinstance(schema.get("default"), (int, float)):
            continue
        default = schema["default"]
        assert default <= schema.get("maximum", default), field_name
        assert default >= schema.get("minimum", default), field_name


def test_vector_search_offers_the_flat_mode_alone() -> None:
    """``vector_search`` offers no graph expansion and no graph observation."""
    (vector_search,) = (tool for tool in _CATALOG if tool.spec.name == "vector_search")
    properties = vector_search.spec.input_schema["properties"]

    assert properties["mode"]["enum"] == ["flat"]
    assert properties["mode"]["default"] == "flat"
    assert "observe_graph" not in properties
