from __future__ import annotations

import pytest

from harborrag_adapters.repositories.graph.falkordb.mapping import FalkorDBMapper

from .fakes import FakeQueryResult, HeaderItem


def test_safe_identifier_accepts_valid_and_rejects_invalid_relationship_types() -> None:
    assert FalkorDBMapper.safe_identifier("knows") == "KNOWS"
    assert FalkorDBMapper.safe_identifier("Related_To_2") == "RELATED_TO_2"

    with pytest.raises(ValueError, match="relationship types must match"):
        FalkorDBMapper.safe_identifier("2bad")

    with pytest.raises(ValueError, match="relationship types must match"):
        FalkorDBMapper.safe_identifier("bad-id")


def test_rows_resolves_header_names_from_tuples_attributes_and_fallback() -> None:
    result = FakeQueryResult(
        header=[(1, "id"), HeaderItem("name"), HeaderItem(None)],
        result_set=[["n1", "Ada", "extra"]],
    )

    rows = FalkorDBMapper.rows(result)

    assert rows == [{"id": "n1", "name": "Ada", "column_2": "extra"}]
