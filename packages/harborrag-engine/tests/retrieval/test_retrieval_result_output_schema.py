from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import jsonschema
import pytest

from harborrag_core.contracts.reader import RetrievalResponse
from harborrag_core.indexing import VectorSearchResult
from harborrag_engine.retrieval.service.result_loader import EvidenceResultLoader
from harborrag_engine.tools.output_schemas import RETRIEVAL_RESULT_SCHEMA
from harborrag_engine.tools.vector_search import _results

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"document_kind": "jira_issue"},
        {
            "document_kind": "confluence_page",
            "document_title": "Release notes",
            "section_path": ["Intro", "Scope"],
            "source_scope_id": "scope-1",
            "source_item_id": "item-1",
            "parent_source_item_id": "parent-1",
            "issue_key": "HBR-1",
            "content_hash": "hash-1",
        },
    ],
    ids=["minimal-payload", "with-document-kind", "full-payload"],
)
def test_vector_search_results_match_the_declared_output_schema(
    extra: dict[str, object],
) -> None:
    """Every key the loader puts on a hit must be declared by the tool's output schema.

    ``metadata`` forbids additional properties, so a key added to the loader but not
    to ``RETRIEVAL_RESULT_SCHEMA`` makes the dispatcher reject every ``vector_search``.
    """
    hit = EvidenceResultLoader.result(_candidate(extra))
    response = cast(RetrievalResponse, SimpleNamespace(results=[hit]))

    for result in _results(response):
        jsonschema.validate(result, RETRIEVAL_RESULT_SCHEMA)


def _candidate(extra: dict[str, object]) -> VectorSearchResult:
    payload: dict[str, object] = {
        "chunk_id": "chunk-1",
        "document_id": "document-1",
        "document_version_id": "version-1",
        "record_kind": "evidence",
        "chunk_kind": ["text"],
        "connector_type": "local",
        "content": "Saved.",
        **extra,
    }
    return VectorSearchResult(id="point-1", score=0.9, raw_score=0.9, payload=payload)
